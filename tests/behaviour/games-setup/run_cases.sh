#!/bin/bash
# The cases of tests/behaviour/test_games_setup.py, inside a privileged arm64 container (loop devices).
# Inputs in /in: busybox (the pinned one), lib/ (system/lib/paperplane), ppgrow (the -DPPGROW_TEST
# build), layout, skel/, liblib/gamessetup.sh and library.tar.gz (a test kit's hooked script and its
# library). Results in /out/<case>/. Run one case by name, or "all".
#
# A "boot" attaches the card file to a loop device with partitions (the kernel reads the MBR, as
# at power-on), makes a fixture root whose /dev/mmcblk0 and /sys/class/block/mmcblk0* are that
# loop device, and runs boot.sh's games_setup_check under the pinned BusyBox ash. A "computer"
# look re-attaches the card and reads it with sfdisk, fsck.fat and a read-only mount.
# Only this script's own loop devices are ever detached.
set -u
BB=/x/bb
P3_START=4751360
# The image's table: p1 BOOT, p2 SYSTEM-A, entry 3 empty, entry 4 SYSTEM-B (sfdisk takes each line's entry
# number from the end of its name).
P12="x1 : start=32768,size=524288,type=b\nx2 : start=557056,size=2097152,type=83\n"
P4="x4 : start=2654208,size=2097152,type=83\n"
MNT=/x/look
mkdir -p "$BB" /x/lib /x/cards /x/dev "$MNT"
cp /in/busybox "$BB/busybox"; chmod 755 "$BB/busybox"
ln -sf busybox "$BB/sh"
for s in /in/lib/*; do sed "1s|.*|#!$BB/sh|" "$s" >"/x/lib/${s##*/}"; chmod +x "/x/lib/${s##*/}"; done
# The setup's sync writes p3 only: sync(2) would wait for every other container's writes too.
echo 'sync() { "$PAPERPLANE_BUSYBOX" sync -f "$SETUP_MNT"; }' >>/x/lib/common.sh
# The test kit's scripts: system/'s with the hooked gamessetup.sh.
mkdir -p /x/liblib
cp /x/lib/* /x/liblib/
sed "1s|.*|#!$BB/sh|" /in/liblib/gamessetup.sh >/x/liblib/gamessetup.sh; chmod +x /x/liblib/gamessetup.sh
LIBRARY_ENV="PAPERPLANE_LIB=/x/liblib PAPERPLANE_TEST_LIBRARY=/in/library.tar.gz"
awk '/^games_setup_check\(\) \{/,/^}/' /in/lib/boot.sh >/x/check.sh
cat >/x/boot-check.sh <<EOF
. /x/lib/common.sh
set_stage() { printf '%s\n' "\$1" >"\$RUN_DIR/stage"; }
. /x/check.sh
games_setup_check
EOF

# The image's MBR, copied to each card: every sfdisk waits 0.25 s before it ends.
truncate -s 4G /x/cards/mbr
printf "label: dos\nlabel-id: 0x5050abcd\n$P12$P4" | sfdisk -q --no-reread /x/cards/mbr

# p3's node is the kernel's own, as on the device; in full_32 the setup has to make it.
mount -t devtmpfs devtmpfs /x/dev

detach() { local l; for l in $(losetup -j "$1" -O NAME -n); do umount "$MNT" 2>/dev/null; losetup -d "$l"; done; }

attach() {
    detach "$1"
    LOOP=$(losetup -f --show -P "$1")
    LN=${LOOP#/dev/}
}

# new_card FILE GiB: an empty card with the image's MBR (p1 BOOT 0x0B, p2 SYSTEM-A 0x83, entry 4 SYSTEM-B 0x83).
new_card() {
    rm -f "$1"
    truncate -s "$2" "$1"
    dd if=/x/cards/mbr of="$1" bs=512 count=1 conv=notrunc 2>/dev/null
}

# boot CARD [ENV=VALUE...]: one boot's check (and setup, if it runs). BOOT_RC.
boot() {
    local card=$1 maj
    shift
    attach "$card"
    rm -rf /x/root
    mkdir -p /x/root/proc /x/root/sys/class/block /x/root/dev /x/root/run/paperplane /x/root/tmp /x/root/mnt/games
    echo "root=/dev/mmcblk0p2 rootwait" >/x/root/proc/cmdline
    ln -s /proc/uptime /x/root/proc/uptime
    ln -s /proc/mounts /x/root/proc/mounts
    ln -s "/sys/class/block/$LN" /x/root/sys/class/block/mmcblk0
    ln -s "/sys/class/block/${LN}p3" /x/root/sys/class/block/mmcblk0p3
    maj=$(cat "/sys/class/block/$LN/dev")
    mknod /x/root/dev/mmcblk0 b "${maj%%:*}" "${maj#*:}"
    case $card in */full_32.img) ;; *) ln -s "/x/dev/${LN}p3" /x/root/dev/mmcblk0p3 ;; esac
    : >/x/root/dev/tty1
    : >/x/root/dev/kmsg
    env -i PATH="$BB" PAPERPLANE_ROOT=/x/root PAPERPLANE_LIB=/x/lib PAPERPLANE_PATH="$BB" \
        PAPERPLANE_BUSYBOX="$BB/busybox" PAPERPLANE_BUILD_ID_FILE=/x/none PAPERPLANE_PPGROW=/in/ppgrow \
        PAPERPLANE_GAMES_LAYOUT="${LAYOUT:-/in/layout}" PAPERPLANE_GAMES_SKEL=/in/skel "$@" \
        "$BB/sh" /x/boot-check.sh >/x/boot.out 2>&1
    BOOT_RC=$?
    # A cut leaves whatever the setup had mounted; the card goes away with it.
    umount /x/root/run/paperplane-games-setup 2>/dev/null
    detach "$card"
}

# record_boot DIR NAME: what the boot left in its run directory.
record_boot() {
    local d=$1/$2
    mkdir -p "$d"
    echo "$BOOT_RC" >"$d/rc"
    cp /x/root/run/paperplane/games_setup "$d/log" 2>/dev/null || : >"$d/nolog"
    cp /x/root/run/paperplane/games_setup.err "$d/err" 2>/dev/null
    cp /x/root/run/paperplane/notes "$d/notes" 2>/dev/null
    cp /x/root/dev/tty1 "$d/tty"
    cp /x/root/dev/kmsg "$d/kmsg"
    cp /x/boot.out "$d/out"
}

# look CARD DIR: the card as a computer would see it.
look() {
    local card=$1 d=$2 maj
    mkdir -p "$d"
    attach "$card"
    sfdisk -d "$LOOP" 2>/dev/null | grep '^/dev' | sed "s|$LOOP|card|" >"$d/table"
    blockdev --getsz "$LOOP" >"$d/disk_sectors"
    if [ -e "/sys/class/block/${LN}p3" ]; then
        maj=$(cat "/sys/class/block/${LN}p3/dev")
        rm -f /x/p3; mknod /x/p3 b "${maj%%:*}" "${maj#*:}"
        dd if=/x/p3 bs=512 count=1 2>/dev/null | od -A d -t x1 -v >"$d/sector0"
        fsck.fat -n -v /x/p3 >"$d/fsck" 2>&1; echo "$?" >"$d/fsck_rc"
        fatlabel /x/p3 >"$d/label" 2>/dev/null
        if mount -t vfat -o ro,utf8 /x/p3 "$MNT" 2>"$d/mount_err"; then
            (cd "$MNT" && find . | LC_ALL=C sort) >"$d/listing"
            (cd "$MNT" && find . -type f -exec sha256sum {} + | LC_ALL=C sort -k2) >"$d/files"
            stat -f -c '%S %b %f' "$MNT" >"$d/statfs"
            umount "$MNT"
        fi
    fi
    dd if="$card" bs=512 count=1 2>/dev/null | sha256sum | cut -c1-64 >"$d/mbr_sha"
    dd if="$card" bs=512 skip=$P3_START count=8192 2>/dev/null | sha256sum | cut -c1-64 >"$d/p3head_sha"
    detach "$card"
}

finals() {
    local sectors
    sectors=$(( $(stat -c %s "$1") / 512 ))
    END=$(( sectors / 2048 * 2048 ))
    FINAL=$(( END - P3_START - 2048 ))
    SETUP=$(( END - P3_START - 1 ))
}

# set_p3 CARD TYPE SECTORS: an MBR p3 written the way a computer's tool would.
set_p3() {
    printf "label: dos\nlabel-id: 0x5050abcd\n${P12}x3 : start=%s,size=%s,type=%s\n$P4" \
        "$P3_START" "$3" "$2" | sfdisk -q --no-reread "$1"
}

skel_listing() { (cd /in/skel && find . | LC_ALL=C sort) >"$1"; }

# ------------------------------------------------------------------ cases

case_full() {   # full_<GiB>: first boot sets up, second boot does nothing
    local gib=${1#full_} o=/out/$1 c=/x/cards/$1.img
    new_card "$c" "${gib}G"
    finals "$c"; echo "$FINAL" >"$o.final"; mkdir -p "$o"; echo "$FINAL" >"$o/final"
    boot "$c"; record_boot "$o" boot1
    look "$c" "$o/after1"
    boot "$c"; record_boot "$o" boot2
    look "$c" "$o/after2"
    rm -f "$c"
}

case_cut() {    # cut_<who>_<point>: a power cut there, then a normal boot
    local o=/out/$1 c=/x/cards/$1.img who point
    who=${1#cut_}; point=${who#*_}; who=${who%%_*}
    new_card "$c" 8G
    finals "$c"; mkdir -p "$o"; echo "$FINAL" >"$o/final"
    if [ "$who" = ppgrow ]; then boot "$c" PPGROW_STOP="$point"; else boot "$c" PAPERPLANE_GAMES_STOP="$point"; fi
    record_boot "$o" boot1
    look "$c" "$o/after1"
    boot "$c"; record_boot "$o" boot2
    look "$c" "$o/after2"
    boot "$c"; record_boot "$o" boot3
    rm -f "$c"
}

case_partial_skeleton() {   # cut while the skeleton was being copied: some of it, one file short
    local o=/out/$1 c=/x/cards/$1.img maj n=0 p
    new_card "$c" 8G
    finals "$c"; mkdir -p "$o"; echo "$FINAL" >"$o/final"
    boot "$c" PAPERPLANE_GAMES_STOP=mount; record_boot "$o" boot1
    attach "$c"
    maj=$(cat "/sys/class/block/${LN}p3/dev"); rm -f /x/p3; mknod /x/p3 b "${maj%%:*}" "${maj#*:}"
    mount -t vfat /x/p3 "$MNT"
    for p in $(cd /in/skel && find . -mindepth 1 -maxdepth 1 -type d | LC_ALL=C sort | head -n 2); do
        mkdir -p "$MNT/$p"; n=$((n + 1))
    done
    head -c 10 /in/skel/README.txt >"$MNT/README.txt"
    umount "$MNT"; detach "$c"
    look "$c" "$o/after1"
    boot "$c"; record_boot "$o" boot2
    look "$c" "$o/after2"
    rm -f "$c"
}

case_foreign_files() {  # unfinished (cut before the finish), then files added on a computer
    local o=/out/$1 c=/x/cards/$1.img maj
    new_card "$c" 8G
    finals "$c"; mkdir -p "$o"; echo "$FINAL" >"$o/final"
    boot "$c" PAPERPLANE_GAMES_STOP=unmount; record_boot "$o" boot1
    attach "$c"
    maj=$(cat "/sys/class/block/${LN}p3/dev"); rm -f /x/p3; mknod /x/p3 b "${maj%%:*}" "${maj#*:}"
    mount -t vfat /x/p3 "$MNT"
    mkdir -p "$MNT/My Games"
    head -c 300000 /dev/urandom >"$MNT/My Games/game one.gba"
    sha256sum "$MNT/My Games/game one.gba" | cut -c1-64 >"$o/user_sha"
    rm -f "$MNT/README.txt"
    umount "$MNT"; detach "$c"
    look "$c" "$o/after1"
    boot "$c"; record_boot "$o" boot2
    look "$c" "$o/after2"
    rm -f "$c"
}

case_library() {    # a test kit's setup: the library unpacked after the skeleton; the second boot does nothing
    local o=/out/$1 c=/x/cards/$1.img
    new_card "$c" 8G
    finals "$c"; mkdir -p "$o"; echo "$FINAL" >"$o/final"
    boot "$c" $LIBRARY_ENV; record_boot "$o" boot1
    look "$c" "$o/after1"
    boot "$c" $LIBRARY_ENV; record_boot "$o" boot2
    look "$c" "$o/after2"
    rm -f "$c"
}

# library_cut: a cut once the library is unpacked, before the unmount. library_partial: a cut before the unpack, then
# part of the library on p3 as a cut during it leaves it (no covers, the gamelist cut short).
case_library_cut() {
    local o=/out/$1 c=/x/cards/$1.img maj
    new_card "$c" 8G
    finals "$c"; mkdir -p "$o"; echo "$FINAL" >"$o/final"
    if [ "$1" = library_cut ]; then
        boot "$c" $LIBRARY_ENV PAPERPLANE_GAMES_STOP=test_library; record_boot "$o" boot1
    else
        boot "$c" $LIBRARY_ENV PAPERPLANE_GAMES_STOP=skeleton; record_boot "$o" boot1
        attach "$c"
        maj=$(cat "/sys/class/block/${LN}p3/dev"); rm -f /x/p3; mknod /x/p3 b "${maj%%:*}" "${maj#*:}"
        mount -t vfat -o utf8 /x/p3 "$MNT"
        "$BB/busybox" tar -xzof /in/library.tar.gz -C "$MNT"
        rm -rf "$MNT/Roms/GBA/boxart"
        head -c 100 /in/skel/README.txt >"$MNT/Roms/GBA/gamelist.xml"
        umount "$MNT"; detach "$c"
    fi
    look "$c" "$o/after1"
    boot "$c" $LIBRARY_ENV; record_boot "$o" boot2
    look "$c" "$o/after2"
    boot "$c" $LIBRARY_ENV; record_boot "$o" boot3
    rm -f "$c"
}

# refuse_<name>: a card setup must not touch. Looked at before and after two boots.
case_refuse() {
    local o=/out/$1 c=/x/cards/$1.img size=8G
    mkdir -p "$o"
    case $1 in
        refuse_too_small) size=3G ;;
    esac
    new_card "$c" "$size"
    finals "$c"
    case $1 in
        refuse_p2_changed)
            printf "label: dos\nlabel-id: 0x5050abcd\nx1 : start=32768,size=524288,type=b\nx2 : start=557056,size=2095104,type=83\n$P4" \
                | sfdisk -q --no-reread "$c" ;;
        refuse_p4_missing)   # the card of an image from before SYSTEM-B: no entry 4
            printf "label: dos\nlabel-id: 0x5050abcd\n$P12" | sfdisk -q --no-reread "$c" ;;
        refuse_p4_other)
            printf "label: dos\nlabel-id: 0x5050abcd\n${P12}x4 : start=2654208,size=2097152,type=c\n" \
                | sfdisk -q --no-reread "$c" ;;
        refuse_p4_moved)
            printf "label: dos\nlabel-id: 0x5050abcd\n${P12}x4 : start=16000000,size=2048,type=83\n" \
                | sfdisk -q --no-reread "$c" ;;
        refuse_p3_in_p4)     # a layout file whose GAMES would start inside SYSTEM-B
            sed 's/^P3_START=.*/P3_START=4743168/' /in/layout >/x/layout-p3-in-p4 ;;
        refuse_user_p3_even) set_p3 "$c" c "$FINAL" ;;
        refuse_user_p3_odd) set_p3 "$c" c "$SETUP" ;;
        refuse_da_wrong_size) set_p3 "$c" da $(( SETUP - 2 )) ;;
        refuse_da_other_fs)
            set_p3 "$c" da "$SETUP"
            # An exFAT-like first sector, as if formatted on a computer.
            printf '\353\166\220EXFAT   ' | dd of="$c" bs=1 seek=$(( P3_START * 512 )) conv=notrunc 2>/dev/null
            head -c 4096 /dev/urandom | dd of="$c" bs=1 seek=$(( P3_START * 512 + 512 )) conv=notrunc 2>/dev/null ;;
        refuse_no_layout) ;;
    esac
    look "$c" "$o/before"
    case $1 in refuse_no_layout) LAYOUT=/x/none ;; refuse_p3_in_p4) LAYOUT=/x/layout-p3-in-p4 ;; *) LAYOUT= ;; esac
    boot "$c"
    record_boot "$o" boot1
    boot "$c"
    record_boot "$o" boot2
    LAYOUT=
    look "$c" "$o/after"
    rm -f "$c"
}

# timing: boot.sh's check on a finished card, 2000 times in one shell, against an empty loop.
case_timing() {
    local o=/out/$1 c=/x/cards/$1.img t0 t1 t2
    mkdir -p "$o"
    new_card "$c" 8G
    boot "$c"; record_boot "$o" boot1
    attach "$c"
    rm -f /x/root/run/paperplane/games_setup /x/root/sys/class/block/*
    ln -s "/sys/class/block/$LN" /x/root/sys/class/block/mmcblk0
    ln -s "/sys/class/block/${LN}p3" /x/root/sys/class/block/mmcblk0p3
    cat >/x/timing.sh <<EOF
. /x/lib/common.sh
set_stage() { :; }
. /x/check.sh
nothing() { card_partition 3; }
i=0; while [ \$i -lt 2000 ]; do \$1; i=\$((i + 1)); done
EOF
    t0=$(date +%s%N)
    env -i PAPERPLANE_ROOT=/x/root PAPERPLANE_LIB=/x/lib PAPERPLANE_PATH="$BB" "$BB/sh" /x/timing.sh true
    t1=$(date +%s%N)
    env -i PAPERPLANE_ROOT=/x/root PAPERPLANE_LIB=/x/lib PAPERPLANE_PATH="$BB" "$BB/sh" /x/timing.sh games_setup_check
    t2=$(date +%s%N)
    echo "loop_ns=$(( (t1 - t0) / 2000 )) check_ns=$(( (t2 - t1) / 2000 ))" >"$o/timing"
    test -e /x/root/run/paperplane/games_setup && echo "ran" >"$o/ran_setup"
    detach "$c"
    rm -f "$c"
}

# image: the built image on an 8 GB card, one boot; GAMES looked at, and the image's own skeleton
# listed for the test to compare. /img/new.img and its staged root in /img/root.
case_image() {
    local o=/out/$1 c=/x/cards/$1.img
    mkdir -p "$o"
    [ -r /img/new.img ] || { echo skipped >"$o/skipped"; return 0; }
    rm -f "$c"; truncate -s 8G "$c"
    dd if=/img/new.img of="$c" bs=1M conv=notrunc,sparse 2>/dev/null
    # The image's own ppgrow (the build without test stops), layout and skeleton, from the root the
    # builder staged for it.
    boot "$c" PAPERPLANE_PPGROW=/img/root/usr/sbin/ppgrow PAPERPLANE_GAMES_SKEL=/img/root/usr/share/paperplane/games \
        PAPERPLANE_GAMES_LAYOUT=/img/root/etc/paperplane-games
    record_boot "$o" boot1
    look "$c" "$o/after"
    (cd /img/root/usr/share/paperplane/games && find . | LC_ALL=C sort) >"$o/skel_listing"
    (cd /img/root/usr/share/paperplane/games && find . -type f -exec sha256sum {} + | LC_ALL=C sort -k2) >"$o/skel_files"
    rm -f "$c"
}

run_case() {
    case $1 in
        full_*) case_full "$1" ;;
        cut_*) case_cut "$1" ;;
        partial_skeleton) case_partial_skeleton "$1" ;;
        foreign_files) case_foreign_files "$1" ;;
        library) case_library "$1" ;;
        library_cut|library_partial) case_library_cut "$1" ;;
        refuse_*) case_refuse "$1" ;;
        timing) case_timing "$1" ;;
        image) case_image "$1" ;;
        *) echo "unknown case $1" >&2; return 2 ;;
    esac
}

skel_listing /out/skel_listing
(cd /in/skel && find . -type f -exec sha256sum {} + | LC_ALL=C sort -k2) >/out/skel_files
for name in "$@"; do
    run_case "$name"
    echo "done $name" >>/out/progress
done
