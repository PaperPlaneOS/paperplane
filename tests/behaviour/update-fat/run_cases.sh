#!/bin/bash
# The cases of tests/behaviour/test_update_fat.py, inside a privileged arm64 container (loop devices): the
# games-setup test image (tests/behaviour/games-setup/Dockerfile: Debian's dosfstools and mtools).
# Inputs in /in: busybox (the root's), ppupdate (the program under test, the build cache's), root/ (a device folder
# for PPUPDATE_ROOT, with a stand-in curl that serves /in/srv), srv/ (the index and the update file).
# Each case makes a FAT32 volume, attaches it to a loop device and mounts it as GAMES, writes, and then, with the
# volume still mounted, copies the volume's file: what reached the card at that moment, as a power cut would leave
# it. Debian's fsck.fat -n and mtools read the copy. Results in /out/<case>/. Run one case by name, or "all".
# Volumes live in the container's own /x, never on the host; only this script's own loop devices are detached.
set -u
BB=/x/bb
mkdir -p "$BB" /x/srv
cp /in/busybox "$BB/busybox"; chmod 755 "$BB/busybox"
ln -sf busybox "$BB/sh"
cp /in/ppupdate /x/ppupdate; chmod 755 /x/ppupdate
cp /in/srv/* /x/srv/

LOOP=
GAMES=
detach() {
    [ -n "$GAMES" ] && umount "$GAMES" 2>/dev/null
    [ -n "$LOOP" ] && losetup -d "$LOOP" 2>/dev/null
    LOOP=
    GAMES=
}
trap detach EXIT

# A fresh device folder and GAMES: a 64 MiB FAT32 volume of 512-byte clusters (long chains), mounted read-write,
# with the folders and files of the device folder's GAMES on it, all written through before the case starts.
start() {
    detach
    rm -rf /x/root /x/games.img
    cp -a /in/root /x/root
    truncate -s 64M /x/games.img
    mkfs.fat -F 32 -s 1 -n GAMES /x/games.img >/dev/null
    LOOP=$(losetup -f --show /x/games.img) || return 1
    GAMES=/x/root/mnt/games
    rm -rf "$GAMES"; mkdir -p "$GAMES"
    mount -t vfat -o rw,noatime "$LOOP" "$GAMES" || return 1
    cp -r /in/root/mnt/games/. "$GAMES/"
    sync
    mkdir -p "/out/$1"
}

# What reached the card now (the volume still mounted): the volume file copied, fsck.fat -n's report, the folder
# listing of DIR with each file's size in bytes, and NAME copied out of the copy.
snapshot() {
    local case=$1 dir=$2 name=$3
    cp /x/games.img /x/cut.img
    fsck.fat -n /x/cut.img >"/out/$case/fsck.txt" 2>&1
    echo "rc=$?" >>"/out/$case/fsck.txt"
    MTOOLS_SKIP_CHECK=1 mdir -a -b -i /x/cut.img "::$dir" >"/out/$case/mdir.txt" 2>&1
    MTOOLS_SKIP_CHECK=1 mdir -a -i /x/cut.img "::$dir" >"/out/$case/mdir-long.txt" 2>&1
    MTOOLS_SKIP_CHECK=1 mcopy -n -i /x/cut.img "::$dir/$name" "/out/$case/got" >/dev/null 2>&1
    rm -f /x/cut.img
}

# ppupdate download into GAMES/Update, then the card at once. download_new_folder: GAMES without Update, which the
# download makes.
download_case() {
    local case=$1
    start "$case" || return 1
    [ "$case" = download ] || { rm -rf "$GAMES/Update"; sync; }
    PPUPDATE_ROOT=/x/root /x/ppupdate download --channel stable "$GAMES" >"/out/$case/stdout" 2>"/out/$case/stderr"
    echo "rc=$?" >>"/out/$case/stdout"
    snapshot "$case" Update "$(cat /in/name)"
}
case_download() { download_case download; }
case_download_new_folder() { download_case download_new_folder; }

# ppupdate install: GAMES is written through before anything else, so a file written just before it (and never
# synced) is on the card even when the install then stops (here at the boot control record, whose tool the
# container cannot run).
case_install() {
    start install || return 1
    head -c 300000 /dev/urandom >"$GAMES/Saves/GBA/fresh.srm"
    cp /x/srv/"$(cat /in/name)" "$GAMES/Update/"
    PPUPDATE_ROOT=/x/root /x/ppupdate install "$GAMES/Update/$(cat /in/name)" >/out/install/stdout 2>/out/install/stderr
    echo "rc=$?" >>/out/install/stdout
    cp "$GAMES/Saves/GBA/fresh.srm" /out/install/want
    snapshot install Saves/GBA fresh.srm
}

# The shell's form, under the root's BusyBox: a file written, synced and renamed. With only the folder synced after
# the rename (the order the download had), and with the file and then the folder synced (the order of the fix).
shell_case() {
    local case=$1
    shift
    start "$case" || return 1
    head -c 300000 /dev/urandom >"$GAMES/new.tmp"
    "$BB/busybox" sync "$GAMES/new.tmp"
    "$BB/busybox" mv "$GAMES/new.tmp" "$GAMES/new.bin"
    local what paths=
    for what; do
        case $what in file) paths="$paths $GAMES/new.bin" ;; folder) paths="$paths $GAMES" ;; esac
    done
    "$BB/busybox" sync $paths
    cp "$GAMES/new.bin" "/out/$case/want"
    snapshot "$case" "" new.bin
}
case_shell_folder_only() { shell_case shell_folder_only folder; }
case_shell_file_then_folder() { shell_case shell_file_then_folder file folder; }

cases=${1:-all}
[ "$cases" = all ] && cases="download download_new_folder install shell_folder_only shell_file_then_folder"
for c in $cases; do
    "case_$c" || echo "case $c: setup failed" >&2
    detach
done
