#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# The device's side of tools/push.py, which sends this script and its files into a folder of /run and runs it there.
# BusyBox ash, with only the applets of the image's /bin/busybox.
#
#   pppush.sh probe             what the host needs to know, as key=value lines, then a line for each path in "paths"
#   pppush.sh push BUILD NEEDS  the files under "files", hashed in "sums", onto the root (NEEDS: none, menu, device, menu+device)
#   pppush.sh undo BUILD        every replaced file back as it was, every added one gone
#   pppush.sh settle BUILD NEEDS  the end of a push that was stopped after its last file
#   pppush.sh status            what is replaced or added now
#
# Exit status: 0 done; 1 refused, every file is as it was; 2 stopped part-way (push again, or undo); 3 done, but the menu
# did not come back or the root is still writable (the message says which).
#
# The state is in /.paperplane-push on the same root, so each of the card's two systems has its own and an update, which
# writes the other partition whole, removes that one's:
#   system      the build id and the partition it belongs to
#   kept/       the first original of each replaced file: a hard link, so keeping it needs no space and the file's
#               place on the root is never empty
#   kept.sums   their hashes; added, dirs: the files and folders that were not there; pushed: what was put, hashed
#   needs       what the pushes needed to take effect
#   new/        a push's files until they are renamed into place
#   old/        pushed files replaced while a program had them open: the kernel refuses to make a root read-only again
#               while it has an open file without a name
# Each step can be cut off: every list is on the card before the first file it names changes.
umask 022
export LC_ALL=C
R=${PP_PUSH_ROOT:-}
PROC=/proc
FACTS=${PP_PUSH_FACTS:-/proc}
BB=${PP_PUSH_BB:-/bin/busybox}
RUN=${PP_PUSH_RUN:-/run}
STABLE=${PP_PUSH_STABLE:-31}
SETTLE=${PP_PUSH_SETTLE:-5}
MARGIN_KB=2048
WORK=$(CDPATH='' cd -- "${0%/*}" && pwd) || exit 1
# The folder is removed at the end: only ever one that was made for it.
case $WORK in */paperplane-push.*) ;; *) echo "pppush: started by tools/push.py only" >&2; exit 1 ;; esac
S=$R/.paperplane-push
LOCK=$RUN/paperplane-push.lock
RW=0
LOCKED=0
TOUCHED=0

bb() { "$BB" "$@"; }
say() { printf '%s\n' "$*" 2>/dev/null; }
refuse() { say "pppush: $*"; exit 1; }
# After the first change: the state on the card says how to go on.
broken() { say "pppush: $*"; say "The change is part-way: push again, or undo."; exit 2; }
first_line() { LINE=; [ ! -r "$1" ] || IFS= read -r LINE <"$1" || :; }

# ------------------------------------------------------------ the system ---

read_system() {
    local w
    first_line "$R/etc/paperplane-build-id"; BUILD=$LINE
    first_line "$FACTS/cmdline"
    PART=
    for w in $LINE; do case $w in root=*) PART=${w#root=} ;; esac; done
    root_mode
}

# MODE (ro or rw) and FSTYPE of the root; MOUNTS: the other mount points.
root_mode() {
    local dev at type opts rest
    MODE=; FSTYPE=; MOUNTS=
    while read -r dev at type opts rest; do
        if [ "$at" = / ]; then
            FSTYPE=$type
            case ,$opts, in *,rw,*) MODE=rw ;; *) MODE=ro ;; esac
        else
            MOUNTS="$MOUNTS$at
"
        fi
    done <"$FACTS/mounts"
}

# state_of: STATE none, ok, or other (another system's: never used on this one).
state_of() {
    STATE=none
    [ -f "$S/system" ] || return 0
    first_line "$S/system"
    if [ "$LINE" = "$BUILD $PART" ]; then STATE=ok; else STATE=other; fi
}

root_free() { # FREE: KiB free on $1
    FREE=$(bb df -Pk "$1" | bb tail -n 1 | { read -r _ _ _ f _; echo "$f"; })
    case $FREE in ''|*[!0-9]*) FREE=0 ;; esac
}

make_rw() {
    RW=1
    bb mount -o remount,rw "$R/" || { RW=0; refuse "the root could not be made writable"; }
}

make_ro() {
    local n
    n=0
    bb sync
    while ! bb mount -o remount,ro "$R/" 2>"$WORK/ro.err"; do
        n=$((n + 1))
        if [ "$n" -ge 5 ]; then
            first_line "$WORK/ro.err"
            say "pppush: the root is STILL WRITABLE ($LINE). Restart the device from its menu; do not switch it off."
            return 1
        fi
        bb sleep 1
    done
    RW=0
}

# Whatever ends this script (but KILL or the power) leaves the root read-only.
at_exit() {
    local rc=$?
    trap '' TERM
    [ "$RW" = 0 ] || make_ro || rc=3
    [ "$LOCKED" = 0 ] || bb rm -rf "$LOCK"
    bb rm -rf "$WORK"
    exit "$rc"
}

# lock_held: true while the script that made the lock still runs. PID: what it wrote.
lock_held() {
    first_line "$LOCK/pid"; PID=$LINE
    [ -n "$PID" ] && bb grep -q pppush "$PROC/$PID/cmdline" 2>/dev/null
}

lock() {
    local n
    n=0
    while ! bb mkdir "$LOCK" 2>/dev/null; do
        ! lock_held || refuse "another push is running on the device"
        # No pid yet: it may be about to write it.
        [ -n "$PID" ] || [ "$n" -ge 2 ] || { n=$((n + 1)); bb sleep 1; continue; }
        bb rm -rf "$LOCK"
    done
    echo $$ >"$LOCK/pid"
    LOCKED=1
    # What a push that was killed left in memory.
    for n in "$RUN"/paperplane-push.*; do
        case $n in "$WORK"|"$LOCK") ;; *) bb rm -rf "$n" ;; esac
    done
}

# ------------------------------------------------------------- processes ---

# stat_of FILE: COMM, PSTATE and PSID of a process; false when it is gone.
stat_of() {
    local line
    line=
    { IFS= read -r line <"$1"; } 2>/dev/null || [ -n "$line" ] || return 1
    COMM=${line#*(}
    COMM=${COMM%)*}
    set -- ${line##*) }
    PSTATE=$1
    PSID=$4
}

# busy: BUSY, why the root must not change now, or empty. A game: RetroArch, PPSSPP, or a port (its programs are on
# the games card, or are the shell and Python that only Ports use).
busy() {
    local f w l
    BUSY=
    [ ! -e "$RUN/paperplane/shutting_down" ] || { BUSY="the device is switching off"; return; }
    for f in "$PROC"/[0-9]*/stat; do
        stat_of "$f" || continue
        [ "$PSTATE" != Z ] || continue
        case $COMM in
            retroarch|PPSSPPSDL|run-ppsspp.sh) BUSY="a game is running ($COMM): close it first"; return ;;
            ppupdate) BUSY="an update is being installed"; return ;;
        esac
    done
    bb ls -l "$PROC"/[0-9]*/exe 2>/dev/null >"$WORK/exes"
    while IFS= read -r l; do
        w=${l##* -> }
        case $w in
            /mnt/games/*|/run/paperplane-gamescard/*|/usr/bin/bash|/usr/bin/python3*|*/retroarch|*/PPSSPPSDL)
                BUSY="a game or port is running ($w): close it first"; return ;;
        esac
    done <"$WORK/exes"
}

menu_pid() { # MENU_PID: the menu in the frontend's session, or empty
    local sid f
    MENU_PID=
    first_line "$RUN/paperplane/frontend.pid"; sid=$LINE
    [ -n "$sid" ] || return 0
    for f in "$PROC"/[0-9]*/stat; do
        stat_of "$f" || continue
        if [ "$PSID" = "$sid" ] && [ "$COMM" = pp-menu ] && [ "$PSTATE" != Z ]; then
            f=${f%/stat}
            MENU_PID=${f##*/}
            return 0
        fi
    done
}

# The menu ends as at a power-off (TERM: it saves and exits) and boot.sh starts it again. boot.sh gives up on a frontend
# after three starts that each lasted under 30 s, so a menu younger than that is given its time first.
restart_menu() {
    local old up t3 n
    menu_pid
    old=$MENU_PID
    [ -n "$old" ] || { say "The menu is not running: restart the device."; return 1; }
    first_line "$RUN/paperplane/t3"; t3=${LINE%%.*}
    case $t3 in ''|*[!0-9]*) t3=0 ;; esac
    while :; do
        read -r up _ <"$PROC/uptime"
        [ $((${up%%.*} - t3)) -lt "$STABLE" ] || break
        bb sleep 1
    done
    busy
    [ -z "$BUSY" ] || { say "The menu was not restarted: $BUSY. Restart the device."; return 1; }
    kill -TERM "$old" 2>/dev/null
    n=0
    while kill -0 "$old" 2>/dev/null && [ "$n" -lt 100 ]; do bb sleep 0.1; n=$((n + 1)); done
    n=0
    while :; do
        menu_pid
        [ -z "$MENU_PID" ] || [ "$MENU_PID" = "$old" ] || break
        n=$((n + 1))
        [ "$n" -lt 200 ] || { say "The menu did not come back. Undo, or restart the device."; return 1; }
        bb sleep 0.1
    done
    old=$MENU_PID
    bb sleep "$SETTLE"
    menu_pid
    [ "$MENU_PID" = "$old" ] || { say "The new menu does not stay up. Undo, then restart the device."; return 1; }
    say "The menu was restarted."
}

# ----------------------------------------------------------------- state ---

# park PATH: the file at PATH keeps a name in old/ when something replaces it.
park() {
    [ -e "$R/$1" ] || return 0
    bb mkdir -p "$S/old" || return 1
    while [ -e "$S/old/$PARKED" ] || [ -e "$S/old/$PARKED.path" ]; do PARKED=$((PARKED + 1)); done
    printf '%s\n' "$1" >"$S/old/$PARKED.path" && bb ln "$R/$1" "$S/old/$PARKED"
}
PARKED=1

# sweep: removes the files in old/ that no program has open. LEFT: how many stay.
sweep() {
    local f p
    LEFT=0
    [ -d "$S/old" ] || return 0
    { bb grep -hs ' (deleted)$' "$PROC"/[0-9]*/maps
      bb ls -l "$PROC"/[0-9]*/exe "$PROC"/[0-9]*/fd 2>/dev/null | bb grep ' (deleted)$'; } >"$WORK/open"
    for f in "$S"/old/*.path; do
        [ -e "$f" ] || continue
        first_line "$f"; p=$LINE
        if [ -n "$p" ] && bb grep -qF "$R/$p (deleted)" "$WORK/open"; then
            LEFT=$((LEFT + 1))
        else
            bb rm -f "${f%.path}" "$f"
        fi
    done
    [ "$LEFT" != 0 ] || bb rm -rf "$S/old"
}

# put_list NAME: $WORK/NAME becomes the state's NAME, whole or not at all.
put_list() {
    bb cp "$WORK/$1" "$S/$1.tmp" && bb sync && bb mv -f "$S/$1.tmp" "$S/$1"
}

has_line() { [ -f "$1" ] && bb grep -qxF -e "$2" "$1"; }

# check_path PATH: a regular file or nothing at a plain place of the root itself, through no link and on no other mount
# (the games card is one). Adds the folders it lacks to $WORK/dirs.
check_path() {
    local rest dir m
    case /$1/ in *//*|*/./*|*/../*) refuse "$1: not a plain path" ;; esac
    case $1 in run/*|proc/*|sys/*|dev/*|tmp/*|mnt/*|.paperplane-push/*) refuse "/$1: not a place of the root" ;; esac
    if [ -L "$R/$1" ] || { [ -e "$R/$1" ] && [ ! -f "$R/$1" ]; }; then refuse "/$1 is not a regular file"; fi
    dir=
    rest=$1
    while :; do
        case $rest in */*) ;; *) break ;; esac
        dir=$dir${dir:+/}${rest%%/*}
        rest=${rest#*/}
        [ ! -L "$R/$dir" ] || refuse "/$dir is a link"
        case $MOUNTS in "/$dir
"*|*"
/$dir
"*) refuse "/$dir is another file system" ;; esac
        if [ ! -d "$R/$dir" ]; then
            [ ! -e "$R/$dir" ] || refuse "/$dir is not a folder"
            has_line "$WORK/dirs" "$dir" || printf '%s\n' "$dir" >>"$WORK/dirs"
        fi
    done
}

hashes() { # the hashes of the paths on stdin, below folder $1
    ( cd "$1" && bb tr '\n' '\0' | bb xargs -0 "$BB" sha256sum 2>/dev/null )
}

same_system() {
    read_system
    [ -n "$BUILD" ] && [ -n "$PART" ] || refuse "this is not a running PaperPlane system"
    [ "$BUILD" = "$1" ] || refuse "the device runs build $BUILD now, not $1"
    [ "$FSTYPE" = ext4 ] || refuse "the root is $FSTYPE, not ext4"
    state_of
    [ "$STATE" != other ] ||
        refuse "the kept files belong to another system ($LINE; this is $BUILD $PART): nothing is changed"
    busy
    [ -z "$BUSY" ] || refuse "$BUSY"
}

# -------------------------------------------------------------- commands ---

cmd_probe() {
    local k v p
    read_system
    state_of
    PP_DEVICE=
    first_line "$FACTS/cmdline"
    [ ! -r "$R/etc/paperplane-device" ] || . "$R/etc/paperplane-device"
    say "device=$PP_DEVICE"
    while IFS='=' read -r k v; do
        case $k in VERSION|CHIP) say "$k=$v" ;; esac
    done 2>/dev/null <"$R/etc/paperplane-release"
    say "build=$BUILD"; say "part=$PART"; say "mode=$MODE"; say "state=$STATE"
    busy; say "busy=$BUSY"
    root_free "$R/"; say "root_kb=$FREE"
    root_free "$WORK"; say "run_kb=$FREE"
    while read -r k v _; do [ "$k" != MemAvailable: ] || say "mem_kb=$v"; done <"$PROC/meminfo"
    [ -f "$WORK/paths" ] || return 0
    : >"$WORK/regular"
    while IFS= read -r p; do
        if [ -L "$R/$p" ]; then say "path link $p"
        elif [ -f "$R/$p" ]; then printf '%s\n' "$p" >>"$WORK/regular"
        elif [ -e "$R/$p" ]; then say "path other $p"
        else say "path absent $p"; fi
    done <"$WORK/paths"
    hashes "$R/" <"$WORK/regular" | while IFS= read -r p; do say "path ${p%%  *} ${p#*  }"; done
}

cmd_push() {
    local p need line
    same_system "$1"
    [ -s "$WORK/sums" ] || refuse "nothing to push"
    ( cd "$WORK/files" && bb sha256sum -c "$WORK/sums" ) >"$WORK/check" 2>&1 || refuse "the files did not arrive whole"
    # The lists as they will be: read from the state, with this push's.
    for p in added dirs kept.sums pushed needs; do
        if [ "$STATE" = ok ] && [ -f "$S/$p" ]; then bb cp "$S/$p" "$WORK/$p"; else : >"$WORK/$p"; fi
    done
    : >"$WORK/keep"
    while IFS= read -r line; do
        p=${line#*  }
        check_path "$p"
        if [ ! -e "$R/$p" ]; then
            [ "$STATE" = ok ] && [ -f "$S/kept/$p" ] || has_line "$WORK/added" "$p" || printf '%s\n' "$p" >>"$WORK/added"
        elif ! has_line "$WORK/added" "$p" && ! { [ "$STATE" = ok ] && [ -f "$S/kept/$p" ]; }; then
            printf '%s\n' "$p" >>"$WORK/keep"
        fi
    done <"$WORK/sums"
    need=$(bb du -sk "$WORK/files"); need=${need%%[!0-9]*}
    root_free "$R/"
    if [ -d "$S/new" ]; then line=$(bb du -sk "$S/new"); FREE=$((FREE + ${line%%[!0-9]*})); fi
    [ $((need + MARGIN_KB)) -le "$FREE" ] ||
        refuse "not enough room on the root: $need KiB and $MARGIN_KB to spare, $FREE KiB free (undo gives room back)"

    make_rw
    if [ "$STATE" = none ]; then
        bb rm -rf "$S"
        bb mkdir -m 700 "$S" && printf '%s\n' "$BUILD $PART" >"$S/system.tmp" && bb sync &&
            bb mv "$S/system.tmp" "$S/system" || refuse "could not write to the root"
    fi
    sweep
    bb rm -rf "$S/new"
    if ! { bb cp -a "$WORK/files" "$S/new" && bb sync; } 2>"$WORK/err"; then
        first_line "$WORK/err"; bb rm -rf "$S/new"; refuse "could not copy to the root: $LINE"
    fi
    # Read back from the card, not from memory.
    [ -n "$R" ] || echo 3 >"$PROC/sys/vm/drop_caches" 2>/dev/null
    ( cd "$S/new" && bb sha256sum -c "$WORK/sums" ) >"$WORK/check" 2>&1 ||
        { bb rm -rf "$S/new"; refuse "the copy on the root is not as sent"; }

    # The lists, then the originals, on the card before anything changes.
    hashes "$R/" <"$WORK/keep" >"$WORK/keep.sums"
    while IFS= read -r line; do
        has_line "$WORK/kept.sums" "$line" || printf '%s\n' "$line" >>"$WORK/kept.sums"
    done <"$WORK/keep.sums"
    if [ -s "$WORK/pushed" ]; then
        bb awk 'NR == FNR { s[substr($0, 67)] = 1; print; next } !(substr($0, 67) in s)' "$WORK/sums" "$WORK/pushed" \
            >"$WORK/pushed.all" && bb mv "$WORK/pushed.all" "$WORK/pushed"
    else
        bb cp "$WORK/sums" "$WORK/pushed"
    fi
    has_line "$WORK/needs" "$2" || printf '%s\n' "$2" >>"$WORK/needs"
    for p in kept.sums added dirs needs pushed; do put_list "$p" || refuse "could not write to the root"; done
    while IFS= read -r p; do
        case $p in */*) bb mkdir -p "$S/kept/${p%/*}" ;; *) bb mkdir -p "$S/kept" ;; esac &&
            bb ln "$R/$p" "$S/kept/$p" || refuse "could not keep the original of /$p"
    done <"$WORK/keep"
    bb sync

    while IFS= read -r p; do
        [ -d "$R/$p" ] || bb mkdir -m 755 "$R/$p" || broken "could not make the folder /$p"
    done <"$WORK/dirs"
    while IFS= read -r line; do
        p=${line#*  }
        has_line "$WORK/keep" "$p" || park "$p" || broken "could not replace /$p"
        bb mv -f "$S/new/$p" "$R/$p" || broken "could not replace /$p"
    done <"$WORK/sums"
    bb sync
    ( cd "$R/" && bb sha256sum -c "$WORK/sums" ) >"$WORK/check" 2>&1 || broken "the files on the root are not as sent"
    bb rm -rf "$S/new"
    say "pushed"
    finish "$2"
}

# finish NEEDS: the menu restarted if that is enough, the root read-only, and what is left to do said.
finish() {
    local rc
    rc=0
    bb sync
    case $1 in
        *menu*device*|*device*menu*) restart_menu || : ;; # and the device after it, said below
        *menu*) restart_menu || rc=3 ;;
    esac
    sweep
    if [ -f "$S/system" ] && [ ! -e "$S/pushed" ] && [ "$LEFT" = 0 ]; then
        bb rm -f "$S/system"
        bb rm -rf "$S"
    fi
    make_ro || { RW=0; exit 3; }
    case $1 in *device*) say "Restart the device for this to take effect." ;; esac
    [ "$LEFT" = 0 ] || say "$LEFT replaced file(s) stay on the root while a program has them open; after a restart the next push or undo removes them."
    exit "$rc"
}

cmd_undo() {
    local p line needs
    same_system "$1"
    if [ "$STATE" = none ]; then
        say "nothing to undo"
        # A push cut off as it began.
        if [ -e "$S" ] || [ "$MODE" = rw ]; then make_rw; bb rm -rf "$S"; make_ro || { RW=0; exit 3; }; fi
        exit 0
    fi
    # The originals are whole before the first one goes back.
    : >"$WORK/kept.sums"
    [ ! -f "$S/kept.sums" ] || while IFS= read -r line; do
        [ ! -f "$S/kept/${line#*  }" ] || printf '%s\n' "$line" >>"$WORK/kept.sums"
    done <"$S/kept.sums"
    if [ -s "$WORK/kept.sums" ]; then
        ( cd "$S/kept" && bb sha256sum -c "$WORK/kept.sums" ) >"$WORK/check" 2>&1 ||
            refuse "a kept original is damaged ($(bb grep -v ': OK$' "$WORK/check" | bb head -n 1)): nothing is changed"
    fi
    needs=
    [ ! -f "$S/needs" ] || while IFS= read -r line; do needs="$needs $line"; done <"$S/needs"
    : >"$WORK/added"; : >"$WORK/dirs"
    [ ! -f "$S/added" ] || bb cp "$S/added" "$WORK/added"
    [ ! -f "$S/dirs" ] || bb tac "$S/dirs" >"$WORK/dirs"

    make_rw
    sweep
    bb rm -rf "$S/new"
    while IFS= read -r line; do
        p=${line#*  }
        # A second name of the same file (a push cut off before its rename) only loses the name in kept/.
        if [ "$(bb stat -c %i "$R/$p" 2>/dev/null)" != "$(bb stat -c %i "$S/kept/$p")" ]; then
            park "$p" && bb mv -f "$S/kept/$p" "$R/$p" || broken "could not put back /$p"
        else
            bb rm -f "$S/kept/$p" || broken "could not put back /$p"
        fi
    done <"$WORK/kept.sums"
    while IFS= read -r p; do
        park "$p" && bb rm -f "$R/$p" || broken "could not remove /$p"
    done <"$WORK/added"
    while IFS= read -r p; do bb rmdir "$R/$p" 2>/dev/null; done <"$WORK/dirs"
    bb sync
    ( cd "$R/" && { [ ! -s "$WORK/kept.sums" ] || bb sha256sum -c "$WORK/kept.sums"; } ) >"$WORK/check" 2>&1 ||
        broken "a file put back is not as it was"
    bb rm -rf "$S/kept" "$S/kept.sums" "$S/added" "$S/dirs" "$S/needs"
    bb rm -f "$S/pushed"
    say "undone"
    finish "$needs"
}

# A push that was stopped after its last file: what it had left to do.
cmd_settle() {
    same_system "$1"
    make_rw
    bb rm -rf "$S/new"
    finish "$2"
}

cmd_status() {
    local line p how
    read_system
    state_of
    say "system $BUILD $PART"
    if lock_held; then say "running"; elif [ "$MODE" != ro ]; then say "mode $MODE"; fi
    case $STATE in
        other) first_line "$S/system"; say "other $LINE"; return 0 ;;
        none) return 0 ;;
    esac
    [ ! -d "$S/old" ] || say "old"
    [ -f "$S/pushed" ] || return 0
    ( cd "$R/" && bb sha256sum -c "$S/pushed" 2>/dev/null ) >"$WORK/check"
    while IFS= read -r line; do
        p=${line#*  }
        if [ -f "$S/kept/$p" ]; then how=replaced; else how=added; fi
        if has_line "$WORK/check" "$p: OK"; then say "file $how $p"; else say "file unfinished $p"; fi
    done <"$S/pushed"
}

# A cut connection takes nothing from under a change: only the output is lost.
trap '' HUP INT PIPE
trap 'exit 2' TERM
trap at_exit EXIT
case ${1:-} in
    probe) cmd_probe ;;
    status) cmd_status ;;
    push) lock; cmd_push "$2" "$3" ;;
    undo) lock; cmd_undo "$2" ;;
    settle) lock; cmd_settle "$2" "$3" ;;
    *) refuse "probe, push, undo, settle or status" ;;
esac
