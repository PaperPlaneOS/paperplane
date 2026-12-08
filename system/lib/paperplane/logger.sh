#!/bin/sh
# Failure evidence on the card, on a test boot (pp_testlog=1) or after a failure (common.sh
# record_on) only. Without a record a boot still does its device's own work here: the SD tuning
# cache (PP_CAP_SDTUNE, save_sdtune), with BOOT read-only unless the cache changed, the panel swap
# file after a boot that swapped the panel (common.sh panel_swap_due, save_panel_swap), and a test
# card's sequence step at a power-off or restart (PP_CAP_SEQUENCE); see write_record. Started after
# the first frame. Each record is built on tmpfs and then copied in one short mount, write, sync,
# unmount cycle on BOOT, so p1 is never mounted while idle and a sudden power-off cannot catch it
# mid-idle. The root filesystem is never remounted or written. The record's own code is
# boot-record.sh, sourced only when a record is written or a sequence steps (record_parts).
#
# Usage: logger.sh            write the record, then rewrite it on each wake-up
#        logger.sh once WHY   write the record once and exit

LIB=${PAPERPLANE_LIB:-/lib/paperplane}
. "$LIB/common.sh"
# The device's facts: the SD tuning cache, the sequence, the loader and the record's device parts.
device_facts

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

write_record() {
    # The boot record only on a test boot or after a failure (common.sh record_on), asked once per
    # write: a failure noted meanwhile is in the next one (record_failure wakes it). Otherwise nothing
    # of the record is read or written, and BOOT is mounted only for the device's own work:
    # - the SD tuning cache (PP_CAP_SDTUNE): until it is saved, or found unchanged, once per boot
    #   (save_sdtune), then not at all. Read-only, and read-write only if the cache changed
    #   (boot_writable), so a boot whose cache is unchanged never has BOOT mounted read-write;
    # - a test image's sequence step (PP_CAP_SEQUENCE, pp_entry= on the command line) at a power-off or
    #   restart, read-write, so the card still moves to its next entry;
    # - the panel swap file after a boot that swapped the panel (panel_swap_due), read-write, once.
    RECORD_NOW=0
    SEQUENCE_STEP=0
    if record_on; then
        RECORD_NOW=1
    else
        case $1 in shutdown-*) [ "${PP_CAP_SEQUENCE:-0}" = 1 ] && sequence_card && SEQUENCE_STEP=1 ;; esac
        [ "$SEQUENCE_STEP" = 1 ] || sdtune_cache || panel_swap_due || return 0
    fi
    acquire_lock || { log_status "FAILED: log lock timed out"; return 1; }
    mkdir -p "$BOOT_MNT" 2>/dev/null
    boot_partition
    # A dirty BOOT is repaired before this process first mounts it.
    [ -n "$FAT_BOOT" ] || { FAT_BOOT=1; fat_marked_dirty 1 && { "$LIB/fatrepair.sh" BOOT; record_on && RECORD_NOW=1; }; }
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
    elif [ "$SEQUENCE_STEP" = 1 ]; then
        sequence_record
        save_panel_swap
        log_status "sequence step only ($1, no pp_testlog=1)"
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

if [ "${1:-}" = once ]; then
    write_record "${2:-once}"
    exit $?
fi
# The logger runs for the record, on a device with the SD tuning cache on any boot, or for the panel swap file
# (start_logger_once starts it for nothing else).
record_on || sdtune_cache || panel_swap_due || exit 0

# Opened before the first write: a wake-up sent meanwhile stays queued. FIFO data
# is discarded once the last holder closes it.
exec 5<>"$LOG_FIFO"
write_record initial
while read -r log_why <&5; do
    write_record "$log_why"
done
