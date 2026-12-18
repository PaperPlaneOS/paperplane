#!/bin/sh
# The boot record, on a test boot (pp_testlog=1), after a failure or with Diagnostic logs on (common.sh record_on)
# only, to GAMES's PaperPlane/logs, or to BOOT's logs/ when GAMES cannot be written (write_record). Without a record a
# boot still does its device's own work on BOOT here: the SD tuning cache (PP_CAP_SDTUNE, save_sdtune), with BOOT
# read-only unless the cache changed, the panel swap file after a boot that swapped the panel (common.sh
# panel_swap_due, save_panel_swap), and a test image's sequence step at a power-off or restart (PP_CAP_SEQUENCE); see
# boot_write. Started after the first frame. Each record is built on tmpfs and then copied: on GAMES in place while it
# is mounted, else in one short mount, write, sync, unmount cycle, as on BOOT, so a partition this mounts is never
# left mounted while idle. The root filesystem is never remounted or written. The record's own code is
# boot-record.sh, sourced only when a record is written or a sequence steps (record_parts).
#
# Usage: logger.sh            write the record, then rewrite it on each wake-up
#        logger.sh once WHY   write the record once and exit
#        logger.sh wake WHY   start the logger if it is due and not running yet, else wake it (the menu, when
#                             Diagnostic logs is turned on)

LIB=${PAPERPLANE_LIB:-/lib/paperplane}
. "$LIB/common.sh"
# The device's facts: the SD tuning cache, the sequence, the loader and the record's device parts.
device_facts

# Diagnostic logs (the menu's setting): while it is on, the menu keeps this file on tmpfs; never on a test boot. Its
# presence is what counts: the record is then due and has every part, as on a test boot (boot-record.sh full_record).
# common.sh record_on asks for it by its path, only after the first frame: one stat of tmpfs.
DIAG_FILE=$RUN_DIR/diag
LOCK_TRIES=${PAPERPLANE_LOCK_TRIES:-50}
# SD tuning cache (kernel patch 1010). The loader hands BOOT's file to the next boot.
SDTUNE_NAME=sdtune.bin
SDTUNE_TEMP=sdtune.tmp
SDTUNE_STATUS=$RUN_DIR/sdtune
SDTUNE_DONE=$RUN_DIR/sdtune.done
SDTUNE_NEW=$RUN_DIR/sdtune.new

log_status() {
    printf '%s\n' "$1" >"$RUN_DIR/log_status" 2>/dev/null
}

acquire_lock() {
    local tries
    tries=0
    while ! mkdir "$LOG_LOCK" 2>/dev/null; do
        tries=$(( tries + 1 ))
        [ "$tries" -lt "$LOCK_TRIES" ] || return 1
        sleep 0.1
    done
    return 0
}

release_lock() {
    rmdir "$LOG_LOCK" 2>/dev/null
}

# The p1 device follows root=, which is /dev/mmcblk0p2 on the kernel command line.
boot_partition() {
    card_partition 1
    BOOT_DEV=$PART_DEV
}

# Copies the kernel's SD tuning record for the root card to BOOT, so that the next
# boot can try its phase first. Once per boot, and only if the record differs from
# the file: written under a temporary name, synced, then renamed over the old one.
# The record must be 24 bytes starting "PPST"; anything else is left alone. A failed
# read or write is tried again with the next record.
save_sdtune() {
    local blk rec new old
    [ -e "$SDTUNE_DONE" ] && return 0
    blk=${BOOT_DEV##*/}
    blk=${blk%p[0-9]}
    rec=$SYS/block/$blk/device/../device/pp_sdtune
    if [ ! -r "$rec" ]; then
        printf 'no record (kernel without patch 0012, or %s not found)\n' "$blk" >"$SDTUNE_STATUS"
        : >"$SDTUNE_DONE"
        return 0
    fi
    if ! cp "$rec" "$SDTUNE_NEW" 2>/dev/null; then
        printf 'FAILED: cannot read %s\n' "$rec" >"$SDTUNE_STATUS"
        return 1
    fi
    new=$(od -An -tx1 -v "$SDTUNE_NEW" 2>/dev/null)
    set -- $new
    if [ "$#" -ne 24 ] || [ "$1$2$3$4" != 50505354 ]; then
        printf 'no usable record (%s bytes)\n' "$#" >"$SDTUNE_STATUS"
        : >"$SDTUNE_DONE"
        return 0
    fi
    old=$(od -An -tx1 -v "$BOOT_MNT/$SDTUNE_NAME" 2>/dev/null)
    if [ "$new" = "$old" ]; then
        printf 'unchanged\n' >"$SDTUNE_STATUS"
        : >"$SDTUNE_DONE"
        return 0
    fi
    if ! boot_writable; then
        printf 'FAILED: cannot mount BOOT read-write\n' >"$SDTUNE_STATUS"
        return 1
    fi
    rm -f "$BOOT_MNT/$SDTUNE_TEMP"
    if [ ! -d "$BOOT_MNT/$SDTUNE_NAME" ] && cp "$SDTUNE_NEW" "$BOOT_MNT/$SDTUNE_TEMP" && sync "$BOOT_MNT/$SDTUNE_TEMP" \
        && mv -f "$BOOT_MNT/$SDTUNE_TEMP" "$BOOT_MNT/$SDTUNE_NAME"; then
        printf 'saved\n' >"$SDTUNE_STATUS"
        : >"$SDTUNE_DONE"
        return 0
    fi
    rm -f "$BOOT_MNT/$SDTUNE_TEMP"
    printf 'FAILED: cannot write %s\n' "$SDTUNE_NAME" >"$SDTUNE_STATUS"
    return 1
}

# The panel swap file on BOOT (extlinux/panel-swap), which U-Boot reads from BOOT on a model with two panels (pp_panel=
# on the command line), whichever partition its extlinux.conf came from: it follows the swap U-Boot used (common.sh
# panel_swap_due), created (empty: U-Boot only looks for it) or removed, once per boot, only when it differs. A failed
# write is tried again with the next record.
PANEL_SWAP_NAME=extlinux/panel-swap
save_panel_swap() {
    local line
    panel_swap_due || return 0
    line=$LINE
    boot_writable || return 1
    case "$line " in
        *,swap=1\ *)
            [ -f "$BOOT_MNT/$PANEL_SWAP_NAME" ] || : >"$BOOT_MNT/$PANEL_SWAP_NAME" || return 1
            printf 'swap 1: %s written\n' "$PANEL_SWAP_NAME" >"$PANEL_SWAP_STATUS" ;;
        *)
            rm -f "$BOOT_MNT/$PANEL_SWAP_NAME" || return 1
            printf 'swap 0: %s removed\n' "$PANEL_SWAP_NAME" >"$PANEL_SWAP_STATUS" ;;
    esac
}

# boot_writable: BOOT mounted read-write, for a write. write_record mounts it read-only when only the
# SD tuning cache is to be compared; then it is unmounted and mounted again read-write, with the same
# two commands as every other mount of it (a remount to read-write would be new here). BOOT_MODE: rw,
# ro, or empty when the second mount failed and BOOT is not mounted.
boot_writable() {
    [ "$BOOT_MODE" = rw ] && return 0
    umount "$BOOT_MNT" || return 1
    BOOT_MODE=
    mount -t vfat -o rw,noatime "$BOOT_DEV" "$BOOT_MNT" || return 1
    BOOT_MODE=rw
}

# The record's own code: boot-record.sh, which sources startup-record.sh and sleep-record.sh. Once per
# process, only when a record is written or a test image's sequence steps, so a boot that only checks
# the SD tuning cache never parses it.
RECORD_PARTS=
record_parts() {
    [ -n "$RECORD_PARTS" ] && return 0
    RECORD_PARTS=1
    . "$LIB/boot-record.sh"
}

# Where a record goes. Every record (a test boot's, a failure's, one with Diagnostic logs on) goes to GAMES's
# PaperPlane/logs as system-<n>.txt and .csv, <n> this boot's log number (log_number), beside the menu's boot-<n>.txt:
# in place while GAMES is mounted read-write at /mnt/games; otherwise (no frontend mounted it, or shutdown.sh has
# unmounted it) mounted at GAMES_PRIVATE for the write, synced and unmounted, never at /mnt/games. A second mount of
# the partition shares the kernel's superblock with the first (fs/super.c get_tree_bdev), so the menu may mount
# /mnt/games meanwhile; the options are mount_games' (common.sh), as the first mount's are the superblock's. BOOT's
# logs/boot-<m> only when GAMES cannot be written (RECORD_FALLBACK says why): no p3, its first-boot setup not finished,
# mounted read-only, a failed mount, a failed write. RECORD_WHERE, after each record, says where it went: "games
# system-<n>", "boot boot-<m>" or "none", for the failure screens (boot.sh, init, menu.sh) and the reboot test.
GAMES_PRIVATE=$PAPERPLANE_ROOT/run/paperplane-games
GAMES_MOUNT_OPTS=rw,noatime,utf8,iocharset=ascii
RECORD_WHERE=$RUN_DIR/record_where
# This boot's log number, shared with the menu (its src/core/log.c takes it the same way, under the same lock).
LOG_NO_FILE=$RUN_DIR/log_no
LOG_NO_LOCK=$RUN_DIR/log_no.lock

# One record: the device's own work on BOOT first (boot_write: the SD tuning cache, the panel swap file, a test image's
# sequence, whose line the record carries), then, when a record is due (common.sh record_on), GAMES's (games_record),
# and BOOT's record only if GAMES's could not be written. Each due record's why, place, start (uptime) and length go to
# RECORD_TIMES, which the next record carries. Returns 1 if a due record was written nowhere or BOOT's own work failed.
RECORD_TIMES=$RUN_DIR/record_times
write_record() {
    local rc s0 t0
    rc=0
    RECORD_FALLBACK=
    RECORD_DONE=
    boot_write "$1" || rc=1
    record_on || return "$rc"
    uptime_now; s0=$UPTIME_NOW; to_ms "$UPTIME_NOW"; t0=$MS
    games_record "$1"
    if [ -n "$RECORD_FALLBACK" ]; then boot_write "$1" || rc=1; fi
    [ -n "$RECORD_DONE" ] || rc=1
    printf '%s\n' "${RECORD_DONE:-none}" >"$RECORD_WHERE.tmp" 2>/dev/null && mv -f "$RECORD_WHERE.tmp" "$RECORD_WHERE"
    uptime_now; to_ms "$UPTIME_NOW"
    printf 'why=%s where=%s start=%s ms=%s\n' "$1" "${RECORD_DONE:-none}" "$s0" "$(( ${MS:-0} - ${t0:-0} ))" \
        >>"$RECORD_TIMES" 2>/dev/null
    return "$rc"
}

# log_no_read: LOG_NO from LOG_NO_FILE, once the menu or a record has taken it; else empty and 1. No fork.
log_no_read() {
    read_first_line "$LOG_NO_FILE"
    LOG_NO=$LINE
    case $LOG_NO in ''|*[!0-9]*|??????*) LOG_NO=; return 1 ;; esac
    while [ "${LOG_NO#0}" != "$LOG_NO" ]; do LOG_NO=${LOG_NO#0}; done
    [ -n "$LOG_NO" ]
}

# log_number DIR: LOG_NO, this boot's one log number: LOG_NO_FILE if the menu or an earlier record took it, else the
# next after DIR's boot_count.txt (GAMES's PaperPlane/logs, the menu's counter), written back, then to LOG_NO_FILE,
# under LOG_NO_LOCK. A counter that is missing or damaged counts as 0, as the menu reads it. A lock left by a process
# that died is passed after LOCK_TRIES looks.
log_number() {
    local n tries held
    log_no_read && return 0
    tries=0
    held=1
    while ! mkdir "$LOG_NO_LOCK" 2>/dev/null; do
        tries=$(( tries + 1 ))
        [ "$tries" -lt "$LOCK_TRIES" ] || { held=0; break; }
        sleep 0.1
    done
    if ! log_no_read; then
        read_first_line "$1/boot_count.txt"
        n=${LINE%%[!0-9]*}
        while [ "${n#0}" != "$n" ]; do n=${n#0}; done
        case $n in ''|??????*) n=0 ;; esac
        [ "$n" -le 99998 ] || n=0
        LOG_NO=$(( n + 1 ))
        printf '%s\n' "$LOG_NO" >"$1/boot_count.txt" 2>/dev/null
        printf '%s\n' "$LOG_NO" >"$LOG_NO_FILE.tmp" && mv -f "$LOG_NO_FILE.tmp" "$LOG_NO_FILE"
    fi
    [ "$held" = 0 ] || rmdir "$LOG_NO_LOCK" 2>/dev/null
    return 0
}

# games_target: GAMES_DIR, GAMES mounted read-write for the record, with GAMES_OWN=1 when mounted here; or
# RECORD_FALLBACK, why it cannot be. A p3 of odd size is a first-boot setup not finished (gamessetup.sh): left alone.
games_target() {
    local dev path fs opts rest found
    GAMES_OWN=0
    GAMES_DIR=
    found=
    if [ -r "$PROC/mounts" ]; then
        while read -r dev path fs opts rest; do
            [ "$path" = /mnt/games ] && { found=$opts; break; }
        done <"$PROC/mounts"
    fi
    if [ -n "$found" ]; then
        case ",$found," in *,ro,*) RECORD_FALLBACK='GAMES is read-only'; return 1 ;; esac
        GAMES_DIR=$GAMES_MNT
        return 0
    fi
    card_partition 3
    [ -e "$PART_DEV" ] || { RECORD_FALLBACK='no GAMES partition'; return 1; }
    read_first_line "$SYS/class/block/${PART_DEV##*/}/size"
    case $LINE in *[13579]) RECORD_FALLBACK='GAMES setup not finished'; return 1 ;; esac
    mkdir -p "$GAMES_PRIVATE" 2>/dev/null
    if ! mount -t vfat -o "$GAMES_MOUNT_OPTS" "$PART_DEV" "$GAMES_PRIVATE"; then
        RECORD_FALLBACK='cannot mount GAMES'
        return 1
    fi
    GAMES_OWN=1
    GAMES_DIR=$GAMES_PRIVATE
}

# The record on GAMES (games_target, then boot-record.sh write_files). RECORD_DONE on success; RECORD_FALLBACK when
# it could not be written there. A lock that timed out leaves both empty: BOOT would wait for the same lock.
games_record() {
    acquire_lock || { log_status "FAILED: log lock timed out"; return 1; }
    RECORD_WHY=$1
    boot_partition
    record_parts
    record_reads
    record_has entry && entry_record
    if games_target; then
        write_files "$1" games || RECORD_FALLBACK=${WRITE_FAILED:-cannot write GAMES}
        [ "$GAMES_OWN" = 0 ] || games_unmount
    fi
    release_lock
    [ -z "$RECORD_FALLBACK" ]
}

# GAMES mounted here for a record: synced and unmounted; if busy, read-only first, then a lazy unmount, as BOOT's.
games_unmount() {
    sync
    if umount "$GAMES_PRIVATE"; then
        printf 'clean\n' >"$RUN_DIR/games_record_unmount"
    else
        mount -o remount,ro "$GAMES_PRIVATE"
        umount -l "$GAMES_PRIVATE"
        printf 'busy, remount,ro then lazy unmount\n' >"$RUN_DIR/games_record_unmount"
    fi
}

# boot_record_due: the record on BOOT: only when GAMES's could not be written this time (RECORD_FALLBACK). No fork.
boot_record_due() {
    [ -n "$RECORD_FALLBACK" ]
}

boot_write() {
    # The record on BOOT only when GAMES's could not be written (boot_record_due). Otherwise nothing of the record is
    # written, and BOOT is mounted only for the device's own work:
    # - the SD tuning cache (PP_CAP_SDTUNE): until it is saved, or found unchanged, once per boot
    #   (save_sdtune), then not at all. Read-only, and read-write only if the cache changed
    #   (boot_writable), so a boot whose cache is unchanged never has BOOT mounted read-write;
    # - a test image's sequence (PP_CAP_SEQUENCE, pp_entry= on the command line): its step at a power-off or restart,
    #   read-write, so the card still moves to its next entry; with a record due, where the card is, read once per
    #   boot (SEQUENCE_STATUS), for the record's sequence= line;
    # - the panel swap file after a boot that swapped the panel (panel_swap_due), read-write, once.
    RECORD_NOW=0
    SEQUENCE_STEP=0
    if boot_record_due; then
        RECORD_NOW=1
    else
        if [ "${PP_CAP_SEQUENCE:-0}" = 1 ] && sequence_card; then
            case $1 in
                shutdown-*) SEQUENCE_STEP=1 ;;
                *) record_on && [ ! -e "$RUN_DIR/sequence" ] && SEQUENCE_STEP=show ;;
            esac
        fi
        [ "$SEQUENCE_STEP" != 0 ] || sdtune_cache || panel_swap_due || return 0
    fi
    acquire_lock || { log_status "FAILED: log lock timed out"; return 1; }
    mkdir -p "$BOOT_MNT" 2>/dev/null
    boot_partition
    # A dirty BOOT is repaired before this process first mounts it (the repair notes a failure: the record follows).
    [ -n "$FAT_BOOT" ] || { FAT_BOOT=1; fat_marked_dirty 1 && "$LIB/fatrepair.sh" BOOT; }
    RECORD_WHY=$1
    if [ "$RECORD_NOW" = 1 ]; then
        record_parts
        record_reads
        BOOT_MODE=rw
    elif [ "$SEQUENCE_STEP" = 1 ]; then
        record_parts
        BOOT_MODE=rw
    elif panel_swap_due; then
        BOOT_MODE=rw
    elif [ "$SEQUENCE_STEP" = show ]; then
        record_parts
        BOOT_MODE=ro
    elif [ -e "$SDTUNE_DONE" ]; then
        release_lock
        return 0
    else
        BOOT_MODE=ro
    fi

    if ! mount -t vfat -o "$BOOT_MODE,noatime" "$BOOT_DEV" "$BOOT_MNT"; then
        log_status "FAILED: cannot mount $BOOT_DEV"
        release_lock
        return 1
    fi
    write_rc=0
    if [ "$RECORD_NOW" = 1 ]; then
        save_panel_swap
        save_sdtune
        { [ "${PP_CAP_SEQUENCE:-0}" = 1 ] || record_has entry; } && sequence_record
        write_files "$1"
        write_rc=$?
        [ "$write_rc" != 0 ] || RECORD_DONE="boot $BOOT_NAME"
    elif [ "$SEQUENCE_STEP" != 0 ]; then
        sequence_record
        save_panel_swap
        sdtune_cache && save_sdtune
        record_on || log_status "sequence step only ($1, no pp_testlog=1)"
    else
        sdtune_cache && save_sdtune
        save_panel_swap
    fi

    sync
    if [ -z "$BOOT_MODE" ]; then
        # boot_writable unmounted it (read-only, so clean) and could not mount it again.
        printf 'clean\n' >"$RUN_DIR/boot_unmount"
    elif umount "$BOOT_MNT"; then
        printf 'clean\n' >"$RUN_DIR/boot_unmount"
    else
        # Read-only first, so the FAT is marked clean even if the lazy unmount leaves it in use
        # (fs/fat/inode.c fat_remount); a lazily unmounted FAT is gone from /proc/mounts.
        mount -o remount,ro "$BOOT_MNT"
        r=$?
        umount -l "$BOOT_MNT"
        printf 'busy, remount,ro rc=%s, lazy unmount rc=%s\n' "$r" "$?" >"$RUN_DIR/boot_unmount"
        log_status "WARNING: unmount of BOOT failed, read-only then lazy unmount used"
    fi
    sync
    release_lock
    return "$write_rc"
}

read_first_line "$BUILD_ID_FILE"
BUILD_ID=${LINE:-unknown}
BOOT_NO=
BOOT_NAME=
BOOT_MODE=
FAT_BOOT=
RECORD_NOW=0
RECORD_FALLBACK=
RECORD_DONE=

if [ "${1:-}" = once ]; then
    write_record "${2:-once}"
    exit $?
fi
if [ "${1:-}" = wake ]; then
    # As start_logger_once, once per boot, but in a session of its own (setsid): the menu that asks is a frontend,
    # whose session shutdown.sh and boot.sh end.
    if record_on && mkdir "$RUN_DIR/logger.started" 2>/dev/null; then
        setsid "$LIB/logger.sh" </dev/null >/dev/null 2>>"$RUN_DIR/logger.err" &
    else
        wake_logger "${2:-wake}"
    fi
    exit 0
fi
# The logger runs for the record, on a device with the SD tuning cache on any boot, or for the panel swap file
# (start_logger_once starts it for nothing else).
record_on || sdtune_cache || panel_swap_due || exit 0
# Off a test boot, at the lowest priority: a game started at power-on (Resume game) runs beside the settled record. A
# test boot's records keep the priority their timings were measured with.
testlog_on || renice -n 19 -p $$ >/dev/null 2>&1

# Opened before the first write: a wake-up sent meanwhile stays queued. FIFO data
# is discarded once the last holder closes it.
exec 5<>"$LOG_FIFO"
write_record initial
while read -r log_why <&5; do
    write_record "$log_why"
done
