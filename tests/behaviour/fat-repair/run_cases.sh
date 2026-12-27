#!/bin/bash
# The cases of tests/behaviour/test_fat_repair.py, inside a privileged arm64 container (loop devices): the
# games-setup test image (tests/behaviour/games-setup/Dockerfile: Debian's dosfstools, e2fsprogs, fdisk, mtools).
# Inputs in /in: busybox (the pinned one), lib/ (system/lib/paperplane), fsck.fat, fsck.exfat and e2fsck
# (packages/dosfstools, packages/exfatprogs and packages/e2fsprogs from the build cache, the programs under test),
# exfat.img (an empty exFAT volume), names/ and sizes.img (volumes from fat_volume.py). Debian's own fsck.fat and
# e2fsck (/usr/sbin) are only the independent judges afterwards (-n, never writing; -a on a copy to compare with),
# and mkfs.fat/mkfs.ext4 make the volumes. Results in /out/<case>/. Run one case by name, or "all". Card files live in
# the container's own /x, never on the host; only this script's own loop devices are ever detached.
#
# A "boot" attaches the volume to a loop device, makes a fixture root whose /dev/mmcblk0p3 (GAMES)
# or /dev/mmcblk0p1 (BOOT) is that loop device, and runs, under the pinned BusyBox ash, boot.sh's
# GAMES check line (cut out of boot.sh, as the device runs it) or logger.sh's BOOT line. A volume is
# made dirty two ways: by the kernel (mounted read-write, files written, the card file copied while it
# is still mounted: a power cut), or by setting the bit as fat_set_state does (byte 65 or 37 |= 1).
set -u
BB=/x/bb
MNT=/x/mnt
mkdir -p "$BB" /x/lib /x/cards "$MNT"
cp /in/busybox "$BB/busybox"; chmod 755 "$BB/busybox"
ln -sf busybox "$BB/sh"
for s in /in/lib/*; do sed "1s|^#!.*|#!$BB/sh|" "$s" >"/x/lib/${s##*/}"; chmod +x "/x/lib/${s##*/}"; done
cp /in/fsck.fat /x/fsck.fat; chmod 755 /x/fsck.fat
# A wrapper that says when it ran, then is the program under test.
cat >/x/fsck-logged <<'EOF'
#!/bin/sh
echo "fsck.fat $*" >>/x/fsck-calls
exec /x/fsck.fat "$@"
EOF
chmod 755 /x/fsck-logged
cp /in/fsck.exfat /x/fsck.exfat; chmod 755 /x/fsck.exfat
sed 's/fsck\.fat/fsck.exfat/g' /x/fsck-logged >/x/fsck-exfat-logged; chmod 755 /x/fsck-exfat-logged
cp /in/e2fsck /x/e2fsck; chmod 755 /x/e2fsck
sed 's/fsck\.fat/e2fsck/g' /x/fsck-logged >/x/e2fsck-logged; chmod 755 /x/e2fsck-logged
# Stand-ins for the timeout case: one that never ends, one that ends at once with 2.
printf '#!/bin/sh\necho "slow $*" >>/x/fsck-calls\nexec /x/bb/busybox sleep 1000\n' >/x/fsck-slow; chmod 755 /x/fsck-slow
# The lines of boot.sh's start that check GAMES, cut out of boot.sh as the device runs them.
grep -A 1 '^# A dirty GAMES is repaired' /in/lib/boot.sh | tail -n 1 >/x/check.sh
cat >/x/boot-check.sh <<EOF
. /x/lib/common.sh
. /x/check.sh
echo "rc=0"
EOF

LOOPS=
detach_all() { local l; umount "$MNT" 2>/dev/null; for l in $LOOPS; do losetup -d "$l" 2>/dev/null; done; LOOPS=; }
attach() { LOOP=$(losetup -f --show "$1"); LOOPS="$LOOPS $LOOP"; }

# fresh ROOT: an empty fixture root.
fresh_root() {
    rm -rf /x/root /x/fsck-calls
    mkdir -p /x/root/proc /x/root/dev /x/root/run/paperplane /x/root/tmp /x/root/usr/sbin
    echo "root=/dev/mmcblk0p2 rootwait" >/x/root/proc/cmdline
    ln -s /proc/uptime /x/root/proc/uptime
    ln -s /proc/mounts /x/root/proc/mounts
    : >/x/root/dev/tty1
    : >/x/root/dev/kmsg
}

# node PART LOOP: /dev/mmcblk0pPART in the fixture root is the loop device.
node() {
    local maj
    maj=$(cat "/sys/class/block/${2#/dev/}/dev")
    mknod "/x/root/dev/mmcblk0p$1" b "${maj%%:*}" "${maj#*:}"
}

run_env() {
    env -i PATH="$BB" PAPERPLANE_ROOT=/x/root PAPERPLANE_LIB=/x/lib PAPERPLANE_PATH="$BB" \
        PAPERPLANE_BUSYBOX="$BB/busybox" PAPERPLANE_BUILD_ID_FILE=/x/none \
        PAPERPLANE_FSCK_FAT="${FSCK:-/x/fsck-logged}" PAPERPLANE_FSCK_EXFAT="${FSCK_EXFAT:-/x/fsck-exfat-logged}" \
        PAPERPLANE_FSCK_EXT4="${FSCK_EXT4:-/x/e2fsck-logged}" "$@"
}

# boot_games CARD [ENV=VALUE...]: one boot's GAMES check. BOOT_RC, BOOT_MS.
boot_games() {
    local card=$1 t0 t1
    shift
    fresh_root
    attach "$card"
    node 3 "$LOOP"
    t0=$(date +%s%N)
    run_env "$@" "$BB/sh" /x/boot-check.sh >/x/boot.out 2>&1
    BOOT_RC=$?
    t1=$(date +%s%N)
    BOOT_MS=$(( (t1 - t0) / 1000000 ))
    detach_all
}

# repair_boot CARD: BOOT's check and repair, the line logger.sh runs (cut out of it).
repair_boot() {
    local card=$1
    fresh_root
    attach "$card"
    node 1 "$LOOP"
    grep -A 1 '^    # A dirty BOOT is repaired' /in/lib/logger.sh | tail -n 1 >/x/logger-check.sh
    run_env "$BB/sh" -c '. /x/lib/common.sh; FAT_BOOT=; . /x/logger-check.sh; echo "fat_boot=$FAT_BOOT"' \
        >/x/boot.out 2>&1
    BOOT_RC=$?
    detach_all
}

# record DIR: what the run left.
record() {
    mkdir -p "$1"
    echo "$BOOT_RC" >"$1/rc"
    cp /x/boot.out "$1/out"
    for f in fat_repair fat_repair.err notes failure stage fat_repair_GAMES.log fat_repair_BOOT.log fat_repair_SD2.log; do
        [ -e "/x/root/run/paperplane/$f" ] && cp "/x/root/run/paperplane/$f" "$1/$f"
    done
    [ -d /x/root/run/paperplane/fat_repair_GAMES.done ] && : >"$1/games_done"
    cp /x/fsck-calls "$1/fsck-calls" 2>/dev/null || :
    cp /x/root/dev/kmsg "$1/kmsg"
    cp /x/root/dev/tty1 "$1/tty1"
}

# byte FILE OFFSET: one byte, decimal.
byte() { od -An -tu1 -j "$2" -N 1 "$1" | tr -d ' '; }

# judge DIR CARD: Debian's fsck.fat -n (never writes), the state byte, and a read-only mount's listing.
judge() {
    local card=$2
    fsck.fat -n "$card" >"$1/judge.txt" 2>&1
    echo "$?" >"$1/judge_rc"
    byte "$card" 65 >"$1/byte65"
    byte "$card" 37 >"$1/byte37"
    attach "$card"
    if mount -t vfat -o ro "$LOOP" "$MNT" 2>"$1/mount.err"; then
        (cd "$MNT" && find . | sort) >"$1/listing"
        umount "$MNT"
    fi
    detach_all
}

# fat32 FILE MiB SPC: a FAT32 volume as ppgrow makes GAMES (32 KiB clusters) or BOOT (4 sectors).
fat32() { rm -f "$1"; truncate -s "${2}M" "$1"; mkfs.fat -F 32 -s "$3" -n GAMES -i 5050abcd "$1" >/dev/null; }

# ext4 FILE MiB: an ext4 volume as another firmware makes a games card.
ext4() { rm -f "$1"; truncate -s "${2}M" "$1"; mkfs.ext4 -q -F -L GAMES "$1"; }

# populate CARD: folders and files through the kernel, unmounted cleanly.
populate() {
    attach "$1"
    mount -t vfat -o rw,noatime,utf8,iocharset=ascii "$LOOP" "$MNT"
    mkdir -p "$MNT/Roms/GBA" "$MNT/Roms/Game Boy Color (GBC)" "$MNT/Saves/GBA" "$MNT/PaperPlane/logs"
    local i
    for i in 1 2 3 4 5 6 7 8; do head -c $(( i * 40000 )) /dev/urandom >"$MNT/Roms/GBA/Game $i (E).gba"; done
    echo "settings" >"$MNT/PaperPlane/settings.txt"
    sync
    umount "$MNT"
    detach_all
}

# power_cut CARD OUT: the card mounted read-write by the kernel, a save written, and OUT copied
# from it while still mounted (what the card holds at a power cut). The original is then unmounted.
power_cut() {
    attach "$1"
    mount -t vfat -o rw,noatime,utf8,iocharset=ascii "$LOOP" "$MNT"
    head -c 65536 /dev/urandom >"$MNT/Saves/GBA/Game 1 (E).srm"
    sync
    cp --sparse=always "$1" "$2"
    umount "$MNT"
    detach_all
}

# entry_offset CARD NAME: byte offset of the 8.3 entry NAME (11 characters, as on disk) in the root
# directory's first cluster, from the BPB. Sets DATA_START (bytes), CLUSTER (bytes), FAT_START (bytes).
bpb() {
    local bps spc res nfats fatsz
    bps=$(od -An -tu2 -j 11 -N 2 "$1" | tr -d ' ')
    spc=$(byte "$1" 13)
    res=$(od -An -tu2 -j 14 -N 2 "$1" | tr -d ' ')
    nfats=$(byte "$1" 16)
    fatsz=$(od -An -tu4 -j 36 -N 4 "$1" | tr -d ' ')
    FAT_START=$(( res * bps ))
    DATA_START=$(( (res + nfats * fatsz) * bps ))
    CLUSTER=$(( spc * bps ))
}
entry_offset() {
    local off=$DATA_START end=$(( DATA_START + CLUSTER )) name
    while [ "$off" -lt "$end" ]; do
        name=$(dd if="$1" bs=1 skip="$off" count=11 2>/dev/null)
        [ "$name" = "$2" ] && { echo "$off"; return 0; }
        off=$(( off + 32 ))
    done
    return 1
}
start_cluster() {
    local hi lo
    hi=$(od -An -tu2 -j $(( $2 + 20 )) -N 2 "$1" | tr -d ' ')
    lo=$(od -An -tu2 -j $(( $2 + 26 )) -N 2 "$1" | tr -d ' ')
    echo $(( hi * 65536 + lo ))
}
put32() { printf "$(printf '\\%03o\\%03o\\%03o\\%03o' $(( $3 & 255 )) $(( ($3 >> 8) & 255 )) $(( ($3 >> 16) & 255 )) $(( ($3 >> 24) & 255 )))" \
    | dd of="$1" bs=1 seek="$2" conv=notrunc 2>/dev/null; }
put8() { printf "$(printf '\\%03o' "$3")" | dd of="$1" bs=1 seek="$2" conv=notrunc 2>/dev/null; }

case_clean() {
    local d=/out/clean c=/x/cards/clean.img before after
    fat32 "$c" 2100 64; populate "$c"
    before=$(sha256sum <"$c")
    boot_games "$c"
    after=$(sha256sum <"$c")
    record "$d"
    [ "$before" = "$after" ] && echo same >"$d/unchanged"
    # The check's cost on a warm cache: 2000 calls under the pinned ash.
    fresh_root; attach "$c"; node 3 "$LOOP"
    run_env "$BB/sh" -c '. /x/lib/common.sh; read -r a _ </proc/uptime; i=0
        while [ $i -lt 2000 ]; do fat_marked_dirty 3 && echo DIRTY; i=$((i+1)); done
        read -r b _ </proc/uptime; echo "$a $b"' >"$d/cost_fast" 2>&1
    detach_all
}

# Boot sectors from the test (/in/oracle/*.bin), each checked; the test compares with the kernel's rule.
case_oracle() {
    fresh_root
    run_env "$BB/sh" -c '. /x/lib/common.sh; for f in /in/oracle/*.bin; do ln -sf "$f" "$PAPERPLANE_ROOT/dev/mmcblk0p3"
        fat_marked_dirty 3; a=$?; /x/lib/fatrepair.sh check "$f"; echo "${f##*/} $a $?"; done
        rm -f "$PAPERPLANE_ROOT/dev/mmcblk0p3"; fat_marked_dirty 3; echo "missing $? alive"' \
        >/out/oracle.txt 2>/out/oracle.err
}

case_dirty_kernel() {
    local d=/out/dirty_kernel c=/x/cards/k.img cut=/x/cards/k-cut.img
    fat32 "$c" 2100 64; populate "$c"; power_cut "$c" "$cut"
    mkdir -p "$d"; byte "$cut" 65 >"$d/byte65_before"
    boot_games "$cut"
    record "$d"
    echo "$BOOT_MS" >"$d/ms"
    judge "$d" "$cut"
    # A second boot: clean now, so nothing runs.
    boot_games "$cut"
    record "$d/second"
}

case_dirty_bit() {
    local d=/out/dirty_bit c=/x/cards/b.img
    fat32 "$c" 2100 64; populate "$c"
    put8 "$c" 65 1
    mkdir -p "$d"; byte "$c" 65 >"$d/byte65_before"
    boot_games "$c"
    record "$d"
    judge "$d" "$c"
}

# Bit 0 only, as the kernel tests it: 0x02 alone is clean, 0x03 is dirty.
case_other_bits() {
    local d=/out/other_bits c=/x/cards/o.img
    fat32 "$c" 256 8; put8 "$c" 65 2
    boot_games "$c"; record "$d/two"
    put8 "$c" 65 3
    boot_games "$c"; record "$d/three"
    judge "$d/three" "$c"
}

case_fat16() {
    local d=/out/fat16 c=/x/cards/f16.img
    rm -f "$c"; truncate -s 64M "$c"; mkfs.fat -F 16 -n BOOT "$c" >/dev/null; populate "$c"
    put8 "$c" 37 1
    # A FAT32-place byte set on a FAT16 volume means nothing (byte 65 is boot code there).
    mkdir -p "$d"; byte "$c" 37 >"$d/byte37_before"
    boot_games "$c"; record "$d"
    judge "$d" "$c"
}

case_damaged() {
    local d=/out/damaged c=/x/cards/dmg.img cut=/x/cards/dmg-cut.img off a b clus
    fat32 "$c" 2100 64
    attach "$c"
    mount -t vfat -o rw,noatime,utf8,iocharset=ascii "$LOOP" "$MNT"
    head -c 100000 /dev/urandom >"$MNT/LOST.BIN"
    head -c 100000 /dev/urandom >"$MNT/CROSSA.BIN"
    head -c 100000 /dev/urandom >"$MNT/CROSSB.BIN"
    echo keep >"$MNT/KEEP.TXT"
    sync; umount "$MNT"; detach_all
    bpb "$c"
    mkdir -p "$d"
    # A lost chain: LOST.BIN's entry deleted, its clusters still taken in the FAT.
    off=$(entry_offset "$c" "LOST    BIN") || { echo "no LOST.BIN entry" >"$d/setup.err"; return; }
    put8 "$c" "$off" 229
    # A cross-link: CROSSB.BIN's first cluster points at CROSSA.BIN's second, so B's chain is still 4
    # clusters (its size) but its last three are A's; B's own last three become a lost chain.
    a=$(start_cluster "$c" "$(entry_offset "$c" "CROSSA  BIN")")
    b=$(start_cluster "$c" "$(entry_offset "$c" "CROSSB  BIN")")
    put32 "$c" $(( FAT_START + b * 4 )) $(( a + 1 ))
    # The second FAT too, as a kernel write would (both copies agree, so this is not "FATs differ").
    put32 "$c" $(( FAT_START + $(od -An -tu4 -j 36 -N 4 "$c" | tr -d ' ') * 512 + b * 4 )) $(( a + 1 ))
    put8 "$c" 65 1
    echo "lost=$off crossa=$a crossb=$b" >"$d/setup"
    fsck.fat -n "$c" >"$d/judge_before.txt" 2>&1; echo "$?" >"$d/judge_before_rc"
    boot_games "$c"; record "$d"
    judge "$d" "$c"
}

case_timeout() {
    local d=/out/timeout c=/x/cards/t.img t0 t1
    fat32 "$c" 256 8; put8 "$c" 65 1
    t0=$(date +%s%N)
    FSCK=/x/fsck-slow boot_games "$c" PAPERPLANE_FAT_REPAIR_LIMIT_S=1
    t1=$(date +%s%N)
    record "$d"
    echo $(( (t1 - t0) / 1000000 )) >"$d/ms"
    pgrep -f "sleep 1000" >"$d/left" || :
    byte "$c" 65 >"$d/byte65"
}

case_no_tool() {
    local d=/out/no_tool c=/x/cards/n.img
    fat32 "$c" 256 8; put8 "$c" 65 1
    FSCK=/x/none boot_games "$c"
    record "$d"
}

case_not_fat() {
    local d=/out/not_fat c=/x/cards/z.img
    rm -f "$c"; truncate -s 64M "$c"
    boot_games "$c"; record "$d/zeros"
    # A device that cannot be read to byte 65.
    head -c 40 /dev/urandom >/x/cards/short.img
    boot_games /x/cards/short.img; record "$d/short"
}

case_boot() {
    local d=/out/boot c=/x/cards/boot.img cut=/x/cards/boot-cut.img
    fat32 "$c" 256 4
    attach "$c"; mount -t vfat -o rw,noatime "$LOOP" "$MNT"; mkdir -p "$MNT/logs"; echo 1 >"$MNT/logs/boot_count.txt"
    sync; umount "$MNT"; detach_all
    attach "$c"; mount -t vfat -o rw,noatime "$LOOP" "$MNT"; echo 2 >"$MNT/logs/boot_count.txt"; sync
    cp --sparse=always "$c" "$cut"; umount "$MNT"; detach_all
    mkdir -p "$d"; byte "$cut" 65 >"$d/byte65_before"
    repair_boot "$cut"; record "$d"
    judge "$d" "$cut"
}

# The card in the second slot, as the menu asks for it; a partition of the boot card is refused.
case_sd2() {
    local d=/out/sd2 c=/x/cards/sd2.img maj
    fat32 "$c" 256 4
    attach "$c"; mount -t vfat -o rw,noatime "$LOOP" "$MNT"; mkdir -p "$MNT/Roms"; sync; umount "$MNT"; detach_all
    put8 "$c" 65 1
    mkdir -p "$d"
    fresh_root
    attach "$c"
    maj=$(cat "/sys/class/block/${LOOP#/dev/}/dev")
    mknod /x/root/dev/mmcblk1p1 b "${maj%%:*}" "${maj#*:}"
    run_env "$BB/sh" /x/lib/fatrepair.sh SD2 /dev/mmcblk1p1 >/x/boot.out 2>&1; echo "rc=$?" >>/x/boot.out
    run_env "$BB/sh" /x/lib/fatrepair.sh SD2 /dev/mmcblk0p3 >"$d/refused" 2>&1; echo "rc=$?" >>"$d/refused"
    record "$d"
    detach_all
    judge "$d" "$c"
}

# slot2 CARD ARGS...: fatrepair.sh SD2 on the card, in the boot the last fresh_root began.
slot2() {
    local maj card=$1
    shift
    attach "$card"
    maj=$(cat "/sys/class/block/${LOOP#/dev/}/dev")
    rm -f /x/root/dev/mmcblk1p1
    mknod /x/root/dev/mmcblk1p1 b "${maj%%:*}" "${maj#*:}"
    run_env PAPERPLANE_FAT_REPAIR_LIMIT_S="${LIMIT:-60}" "$BB/sh" /x/lib/fatrepair.sh SD2 /dev/mmcblk1p1 "$@" \
        >/x/boot.out 2>&1; BOOT_RC=$?
    detach_all
}

# judge_exfat DIR CARD: the volume flags, the checker's own look (-n, never writes) and a read-only mount's listing.
judge_exfat() {
    byte "$2" 106 >"$1/flags"
    /x/fsck.exfat -n "$2" >"$1/judge.txt" 2>&1
    echo "$?" >"$1/judge_rc"
    attach "$2"
    if mount -t exfat -o ro "$LOOP" "$MNT" 2>"$1/mount.err"; then
        (cd "$MNT" && find . | sort) >"$1/listing"
        cat "$MNT/Saves/kept.srm" >"$1/kept" 2>/dev/null
        umount "$MNT"
    fi
    detach_all
}

# judge_ext4 DIR CARD: the state and incompat bytes, the independent e2fsck's look (-fn, never writes) and a read-only
# mount's listing.
judge_ext4() {
    byte "$2" 1082 >"$1/state"
    byte "$2" 1120 >"$1/incompat"
    e2fsck -fn "$2" >"$1/judge.txt" 2>&1
    echo "$?" >"$1/judge_rc"
    grep -qE 'Fix\? no|WARNING' "$1/judge.txt" && echo 1 >"$1/judge_clean" || echo 0 >"$1/judge_clean"
    attach "$2"
    if mount -t ext4 -o ro,norecovery "$LOOP" "$MNT" 2>"$1/mount.err"; then
        (cd "$MNT" && find . | sort) >"$1/listing"
        cat "$MNT/Saves/kept.srm" >"$1/kept" 2>/dev/null
        umount "$MNT"
    fi
    detach_all
}

# exFAT cards of the second slot, one after the other in one boot: clean; pulled while written to; the same card again,
# now clean, with and without "force"; one whose folders and allocation bitmap disagree; a checker that never ends.
case_exfat() {
    local d=/out/exfat c=/x/cards/exfat.img cut=/x/cards/exfat-cut.img sum
    mkdir -p "$d/clean" "$d/cut" "$d/again" "$d/force" "$d/damaged" "$d/stopped"
    cp /in/exfat.img "$c"
    attach "$c"; mount -t exfat -o rw,iocharset=utf8 "$LOOP" "$MNT"
    mkdir -p "$MNT/Roms/GBA" "$MNT/Saves"; echo save >"$MNT/Saves/kept.srm"; sync; umount "$MNT"; detach_all
    fresh_root
    sum=$(sha256sum <"$c"); slot2 "$c"; record "$d/clean"
    [ "$sum" = "$(sha256sum <"$c")" ] && echo same >"$d/clean/unchanged"

    attach "$c"; mount -t exfat -o rw,iocharset=utf8 "$LOOP" "$MNT"
    # fsync, not syncfs: before Linux 7 the driver's syncfs took the mark off.
    head -c 300000 /dev/urandom | dd of="$MNT/Roms/GBA/new.gba" bs=300000 iflag=fullblock conv=fsync 2>/dev/null
    cp "$c" "$cut"
    umount "$MNT"; detach_all
    byte "$cut" 106 >"$d/cut/flags_before"
    slot2 "$cut"; record "$d/cut"; judge_exfat "$d/cut" "$cut"
    rm -f /x/fsck-calls
    slot2 "$cut"; record "$d/again"
    slot2 "$cut" force; record "$d/force"

    # Eight clusters of the new file marked free in the bitmap, at the start of the clusters.
    cp "$c" "$cut"
    put8 "$cut" $(( 256 * 512 + 1 )) 0
    put8 "$cut" 106 2
    rm -f /x/fsck-calls
    slot2 "$cut"; record "$d/damaged"; judge_exfat "$d/damaged" "$cut"

    put8 "$cut" 106 2
    FSCK_EXFAT=/x/fsck-slow LIMIT=1 slot2 "$cut"; record "$d/stopped"
    byte "$cut" 106 >"$d/stopped/flags"
    pgrep -f 'sleep 1000' >"$d/stopped/left"
}

# ext4 cards of the second slot: clean; copied while written to (the journal needs recovery); again clean; forced;
# a counter wrong (damage); and a checker that never ends.
case_ext4() {
    local d=/out/ext4 c=/x/cards/ext4.img cut=/x/cards/ext4-cut.img sum
    mkdir -p "$d/clean" "$d/cut" "$d/again" "$d/force" "$d/damaged" "$d/stopped"
    ext4 "$c" 64
    attach "$c"; mount -t ext4 -o rw,noatime "$LOOP" "$MNT"
    mkdir -p "$MNT/Roms/GBA" "$MNT/Saves"; echo save >"$MNT/Saves/kept.srm"; echo card >"$MNT/Roms/GBA/card.gba"
    sync; umount "$MNT"; detach_all
    fresh_root
    sum=$(sha256sum <"$c"); slot2 "$c"; record "$d/clean"
    [ "$sum" = "$(sha256sum <"$c")" ] && echo same >"$d/clean/unchanged"

    attach "$c"; mount -t ext4 -o rw,noatime "$LOOP" "$MNT"
    head -c 300000 /dev/urandom >"$MNT/Roms/GBA/new.gba"
    echo save2 >"$MNT/Saves/kept.srm"
    sync
    cp --sparse=always "$c" "$cut"
    umount "$MNT"; detach_all
    byte "$cut" 1082 >"$d/cut/state_before"
    byte "$cut" 1120 >"$d/cut/incompat_before"
    rm -f /x/fsck-calls
    slot2 "$cut"; record "$d/cut"; judge_ext4 "$d/cut" "$cut"
    rm -f /x/fsck-calls
    slot2 "$cut"; record "$d/again"
    rm -f /x/fsck-calls
    slot2 "$cut" force; record "$d/force"

    # A preened repair of damage: the free-block count one block, with the superblock checksum updated.
    cp --sparse=always "$c" "$cut"
    debugfs -w -R "ssv free_blocks_count 1" "$cut" >"$d/damaged/setup.log" 2>&1
    rm -f /x/fsck-calls
    slot2 "$cut" force; record "$d/damaged"; judge_ext4 "$d/damaged" "$cut"

    FSCK_EXT4=/x/fsck-slow LIMIT=1 slot2 "$cut" force; record "$d/stopped"
    pgrep -f 'sleep 1000' >"$d/stopped/left"
}

# contents DIR CARD: every file and what is in it, on a mount with the device's options.
contents() {
    attach "$2"
    mount -t vfat -o ro,utf8,iocharset=ascii "$LOOP" "$MNT" 2>"$1/mount.err" &&
        (cd "$MNT" && find . -type f -printf '%P\0' | while IFS= read -r -d '' f; do printf '%s\t%s\n' "$f" "$(cat "$f")"; done) >"$1/contents"
    detach_all
}

# Volumes with shared short names, repaired by the program under test and, to compare, by Debian's.
case_names() {
    local f d c=/x/cards/names.img
    for f in /in/names/*.img; do
        d=/out/names/$(basename "$f" .img)
        cp "$f" "$c"
        boot_games "$c"; record "$d"
        judge "$d" "$c"
        contents "$d" "$c"
        /x/fsck.fat -n "$c" >"$d/again.txt" 2>&1; echo "$?" >"$d/again_rc"
        cp --sparse=always "$c" "$d/card.img"
        cp "$f" "$c"
        fsck.fat -a "$c" >"$d/debian.txt" 2>&1
        cmp -s "$c" "$d/card.img" && echo same >"$d/as_debian"
    done
}

# Files up to 4 GiB in clusters of 32 KiB, repaired twice. The volume's file ends after the root folder; nothing but
# their last bytes is ever written.
case_sizes() {
    local d=/out/sizes c=/x/cards/sizes.img f n size
    mkdir -p "$d"
    size=$(stat -c %s /in/sizes.img)
    cp /in/sizes.img "$c"; truncate -s 16G "$c"
    attach "$c"
    mount -t vfat -o rw,noatime,utf8,iocharset=ascii "$LOOP" "$MNT"
    for f in "$MNT"/*; do printf 'the end' | dd of="$f" bs=1 seek=$(( $(stat -c %s "$f") - 7 )) conv=notrunc 2>/dev/null; done
    umount "$MNT"
    detach_all
    for n in 1 2; do
        put8 "$c" 65 1
        head -c "$size" "$c" >"$d/before$n"
        boot_games "$c"; record "$d/$n"
        /x/fsck.fat -n "$c" >"$d/$n/again.txt" 2>&1; echo "$?" >"$d/$n/again_rc"
        head -c "$size" "$c" >"$d/after$n"
        attach "$c"
        mount -t vfat -o ro,utf8,iocharset=ascii "$LOOP" "$MNT"
        for f in "$MNT"/*; do printf '%s\t%s\t%s\n' "${f##*/}" "$(stat -c %s "$f")" "$(tail -c 7 "$f")"; done >"$d/$n/files"
        umount "$MNT"
        detach_all
    done
    rm -f "$c"
}

# Stopped part way: it reports more than a pipe holds, so it is still checking when the reader goes.
case_names_stopped() {
    local d=/out/names_stopped c=/x/cards/stopped.img
    mkdir -p "$d"
    cp /in/names/many.img "$c"
    /x/fsck.fat -a "$c" 2>&1 | head -c 4096 >"$d/log"
    echo "${PIPESTATUS[0]}" >"$d/rc"
    cmp -s "$c" /in/names/many.img && echo same >"$d/unchanged"
}

# 128 GB, sparse, with SIZE_FILES files in nested folders through the kernel, then dirty (the bit, as
# the kernel sets it: copying a sparse 128 GB file while mounted is too slow here). The repair's time
# and how much it read from the card (the loop device's sectors read, page cache dropped first).
case_timing() {
    local d=/out/timing c=/x/cards/big.img n=${SIZE_FILES:-20000} s f k t0 t1 r0 r1
    mkdir -p "$d"
    rm -f "$c"; truncate -s 128G "$c"; mkfs.fat -F 32 -s 64 -n GAMES "$c" >/dev/null
    attach "$c"
    mount -t vfat -o rw,noatime,utf8,iocharset=ascii "$LOOP" "$MNT"
    k=0
    for s in $(seq 1 20); do
        for f in $(seq 1 10); do
            mkdir -p "$MNT/Roms/System $s/Folder $f"
        done
    done
    t0=$(date +%s)
    while [ "$k" -lt "$n" ]; do
        s=$(( k % 20 + 1 )); f=$(( k / 20 % 10 + 1 ))
        head -c $(( (k % 7 + 1) * 9000 )) /dev/zero >"$MNT/Roms/System $s/Folder $f/Game number $k (USA).bin"
        k=$(( k + 1 ))
    done
    # A few large ones, as ROMs are: 40 of 32 MB.
    for k in $(seq 1 40); do head -c 33554432 /dev/zero >"$MNT/Roms/System 1/Big game $k.iso"; done
    sync; umount "$MNT"
    echo "populate_s=$(( $(date +%s) - t0 ))" >"$d/info"
    detach_all
    put8 "$c" 65 1
    fsck.fat -n "$c" >"$d/judge_before.txt" 2>&1
    fresh_root; attach "$c"; node 3 "$LOOP"
    blockdev --flushbufs "$LOOP"
    r0=$(awk '{print $3}' "/sys/class/block/${LOOP#/dev/}/stat")
    t0=$(date +%s%N)
    run_env "$BB/sh" /x/boot-check.sh >/x/boot.out 2>&1
    BOOT_RC=$?
    t1=$(date +%s%N)
    r1=$(awk '{print $3}' "/sys/class/block/${LOOP#/dev/}/stat")
    detach_all
    echo "ms=$(( (t1 - t0) / 1000000 )) sectors_read=$(( r1 - r0 )) files=$n" >>"$d/info"
    record "$d"
    fsck.fat -n "$c" >"$d/judge.txt" 2>&1; echo "$?" >"$d/judge_rc"
    byte "$c" 65 >"$d/byte65"
    rm -f "$c"
}

ALL="oracle clean dirty_kernel dirty_bit other_bits fat16 damaged timeout no_tool not_fat boot sd2 exfat ext4 names names_stopped sizes"
want=${1:-all}
[ "$want" = all ] && want=$ALL
for c in $want; do
    "case_$c" >"/out/$c.trace" 2>&1
    detach_all
done
echo done >/out/finished
