# netapps.sh: what PaperPlane's network services share (ppts: Tailscale; ppsync: Syncthing), sourced after common.sh.
#
# When they run: each only while its saved switch is on and Wi-Fi is on with a lease, after the clock's sync attempt
# for that connection (pptime runs "ppnet follow" when its attempt ends and that writes CLOCK), never on the boot
# path. Stopped at Wi-Fi off, sleep and power-off (ppnet stop, from ppwifi and shutdown.sh). Frozen while a game runs:
# the frontend writes its pid to HELD and sends SIGSTOP to each service's process group before the game starts, then
# removes HELD and sends SIGCONT after it ends, and runs "ppnet release" (a start held back meanwhile, Syncthing's
# rescan). A start that finds HELD is noted as pending; a service that starts while HELD appears freezes itself.
#
# Each service runs in its own session (setsid), so its process group is its pid; its pid file is in its run folder.

NET_RUN=${PPNET_RUN:-$PAPERPLANE_ROOT/run/ppnet}
WIFI_RUN=${PPWIFI_RUN:-$PAPERPLANE_ROOT/run/ppwifi}
PIDPROC=${PPNET_PIDPROC:-/proc}
HELD=$NET_RUN/held
CLOCK=$NET_RUN/clock
PENDING=$NET_RUN/pending
NA_SYS=${PPNET_SYS:-$SYS}
NA_SYNC_RUN=${PPSYNC_RUN:-$PAPERPLANE_ROOT/run/ppsync}
NA_TS_RUN=${PPTS_RUN:-$PAPERPLANE_ROOT/run/ppts}

na_now_ms() {
    local s i f
    s=
    read -r s _ <"$PIDPROC/uptime" 2>/dev/null || :
    i=${s%%.*}
    f=${s#*.}
    f=${f#0}
    is_uint "$i" || i=0
    is_uint "$f" || f=0
    NOW_MS=$(( i * 1000 + f * 10 ))
}

# na_log FILE WORDS...: one line, uptime in ms first. Never an address, a key or a URL.
na_log() {
    local f
    f=$1
    shift
    na_now_ms
    printf '%s %s\n' "$NOW_MS" "$*" >>"$f" 2>/dev/null
}

# A small file written whole: a reader sees the old or the new contents.
na_put() {
    printf '%s\n' "$2" >"$1.tmp.$$" 2>/dev/null && mv -f "$1.tmp.$$" "$1"
}

# COMM_OF, ST_OF and PPID_OF of pid $1 from /proc/PID/stat ("pid (comm) S ppid ..."); false when it is gone or a
# zombie.
na_proc_of() {
    local line rest
    is_uint "$1" || return 1
    line=
    IFS= read -r line 2>/dev/null <"$PIDPROC/$1/stat" || [ -n "$line" ] || return 1
    COMM_OF=${line#*(}
    COMM_OF=${COMM_OF%)*}
    rest=${line##*) }
    ST_OF=${rest%% *}
    rest=${rest#* }
    PPID_OF=${rest%% *}
    [ "$ST_OF" != Z ] && [ "$ST_OF" != X ]
}

# na_pid FILE COMM: PID from the pid file when that process is still COMM, else empty.
na_pid() {
    read_first_line "$1"
    PID=
    na_proc_of "$LINE" && [ "$COMM_OF" = "$2" ] && PID=$LINE
    return 0
}

# Wi-Fi is on, has a lease, and the clock's sync attempt for it is over.
na_net_ready() {
    read_first_line "$WIFI_RUN/state"
    [ "$LINE" = on ] && [ -e "$WIFI_RUN/lease" ] && [ -e "$CLOCK" ]
}

# A sleep or a power-off under way: WHY says which.
na_stopping() {
    if [ -e "$WIFI_RUN/shutdown" ] || [ -e "$RUN_DIR/shutting_down" ]; then WHY=shutting_down; return 0; fi
    if [ -e "$WIFI_RUN/asleep" ]; then WHY=asleep; return 0; fi
    return 1
}

# A game runs: HELD names a frontend that is still there (a frontend that died leaves no hold).
na_held() {
    read_first_line "$HELD"
    is_uint "$LINE" && na_proc_of "$LINE"
}

# na_saved_on FILE: the switch on GAMES says 1.
na_saved_on() {
    read_first_line "$1"
    [ "$LINE" = 1 ]
}

# na_save FILE 0|1 LOG: the switch on GAMES, synced. False without GAMES.
na_save() {
    is_mounted /mnt/games || { na_log "$3" "save failed games=not-mounted value=$2"; return 1; }
    mkdir -p "${1%/*}" 2>/dev/null
    if na_put "$1" "$2"; then
        sync
        na_log "$3" "saved enabled=$2"
        return 0
    fi
    na_log "$3" "save failed value=$2"
    return 1
}

# na_pending_add NAME / na_pending_has NAME / na_pending_drop NAME: a start held back while a game runs.
na_pending_add() {
    mkdir -p "$PENDING" 2>/dev/null && : >"$PENDING/$1"
}

na_pending_has() {
    [ -e "$PENDING/$1" ]
}

na_pending_drop() {
    rm -f "$PENDING/$1"
}

# na_freeze_if_held PID LOG: a service that started just as a game began freezes, as the frontend would have frozen it.
# The frontend writes HELD before it reads the pid files, and a start writes its pid file before it looks here, so one
# of the two always sees the other.
na_freeze_if_held() {
    na_held || return 0
    kill -STOP "-$1" 2>/dev/null
    na_log "$2" "frozen at start pid=$1"
}

# na_gone PID COMM TENTHS: waits up to TENTHS for the process to end, looking every 0.02 s (a stop usually ends within
# a few looks); false if it is still there.
na_gone() {
    local n
    n=0
    while na_proc_of "$1" && [ "$COMM_OF" = "$2" ]; do
        [ "$n" -ge $(( $3 * 5 )) ] && return 1
        sleep 0.02
        n=$(( n + 1 ))
    done
    return 0
}

# na_stop PID COMM TENTHS: TERM to the service's group, CONT so that a frozen one handles it, KILL after TENTHS, then
# a moment for it to go. KILLED says whether KILL was needed.
na_stop() {
    KILLED=0
    na_gone "$1" "$2" 0 && return 0
    kill -TERM "-$1" 2>/dev/null || kill -TERM "$1" 2>/dev/null
    kill -CONT "-$1" 2>/dev/null || kill -CONT "$1" 2>/dev/null
    na_gone "$1" "$2" "$3" && return 0
    kill -KILL "-$1" 2>/dev/null || kill -KILL "$1" 2>/dev/null
    KILLED=1
    na_gone "$1" "$2" 5
    return 0
}

# na_spawn NICE OUT PROGRAM ARGS...: PROGRAM in a session of its own (so its process group is its pid), at nice NICE
# and the lowest best-effort I/O priority, its output appended to OUT. NA_PID: its pid, which stays the program's
# (setsid, sh and the program each exec the next).
na_spawn() {
    local nice out
    nice=$1
    out=$2
    shift 2
    setsid sh -c 'renice -n "$0" -p $$ >/dev/null 2>&1; ionice -c 2 -n 7 -p $$ >/dev/null 2>&1; exec "$@"' \
        "$nice" "$@" </dev/null >>"$out" 2>&1 &
    NA_PID=$!
}

# na_loopback: the loopback interface up; the kernel gives it 127.0.0.1 when it comes up. Nothing on the boot path needs
# it, so it stays down until a service starts: Syncthing's REST API is on 127.0.0.1, and with the loopback down and
# Wi-Fi's default route a connection there leaves by Wi-Fi and is never answered (each call runs to its time limit).
na_loopback() {
    read_first_line "$NA_SYS/class/net/lo/flags"
    case $LINE in
        0x*) [ $(( LINE & 1 )) = 1 ] && return 0 ;;
    esac
    "$BUSYBOX" ip link set lo up 2>/dev/null
}

# na_lock TENTHS: the lock of the service whose run folder is R (a directory holding its holder's pid), so that a start,
# a stop and a switch never run over each other. A lock whose holder has gone is taken over; after TENTHS it is taken
# whatever holds it (every holder ends within its own limits, so this only covers a holder that hangs). NA_LOCKED: the
# lock held.
na_lock() {
    local n
    n=0
    mkdir -p "$R" 2>/dev/null
    while ! mkdir "$R/lock" 2>/dev/null; do
        read_first_line "$R/lock/pid"
        if [ "$n" -ge "$1" ] || { is_uint "$LINE" && ! na_proc_of "$LINE"; }; then
            rm -rf "$R/lock"
        else
            sleep 0.1
        fi
        n=$(( n + 1 ))
        [ "$n" -gt $(( $1 + 20 )) ] && return 1
    done
    printf '%s\n' "$$" >"$R/lock/pid"
    NA_LOCKED=$R/lock
}

na_unlock() {
    [ -n "${NA_LOCKED:-}" ] && rm -rf "$NA_LOCKED"
    NA_LOCKED=
}

# na_sweep: every process named $PPSYNC_COMM or $PPTS_COMM that leads its own session (each service runs under setsid)
# and is not in its pid file is killed, then waited for at most 0.5 s: a service left running would keep GAMES busy at
# a power-off. Reads /proc only; SWEPT: how many.
na_sweep() {
    local st line comm pid known
    SWEPT=0
    known=
    for st in "$NA_SYNC_RUN/pid" "$NA_TS_RUN/pid"; do
        read_first_line "$st"
        known="$known $LINE "
    done
    for st in "$PIDPROC"/[0-9]*/stat; do
        line=
        IFS= read -r line 2>/dev/null <"$st" || [ -n "$line" ] || continue
        comm=${line#*(}
        comm=${comm%)*}
        [ "$comm" = "${PPSYNC_COMM:-syncthing}" ] || [ "$comm" = "${PPTS_COMM:-tailscaled}" ] || continue
        pid=${line%% *}
        set -- ${line##*) }
        [ "${4:-}" = "$pid" ] || continue
        case $known in *" $pid "*) continue ;; esac
        kill -KILL "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null
        SWEPT=$(( SWEPT + 1 ))
        na_gone "$pid" "$comm" 5
    done
}

# na_probe: on a test boot, ppnet's probe (one line a minute while a service runs), started once.
na_probe() {
    testlog_on || return 0
    read_first_line "$NET_RUN/probe"
    is_uint "$LINE" && na_proc_of "$LINE" && return 0
    mkdir -p "$NET_RUN" 2>/dev/null
    setsid "${PPNET_SELF:-$LIB/ppnet}" __probe </dev/null >/dev/null 2>&1 &
    na_put "$NET_RUN/probe" "$!"
}

# na_mem PID: RSS_KB, HWM_KB (peak) and CPU_T (user and system time in clock ticks) of a process; empty when gone.
na_mem() {
    local k v rest
    RSS_KB=; HWM_KB=; CPU_T=
    while read -r k v rest; do
        case $k in
            VmRSS:) RSS_KB=$v ;;
            VmHWM:) HWM_KB=$v ;;
        esac
    done 2>/dev/null <"$PIDPROC/$1/status"
    rest=
    IFS= read -r rest 2>/dev/null <"$PIDPROC/$1/stat" || return 0
    set -- ${rest##*) }
    # Fields 14 and 15 of stat are utime and stime; after "comm)" they are the 12th and 13th words.
    is_uint "${12:-}" && is_uint "${13:-}" && CPU_T=$(( ${12} + ${13} ))
    return 0
}
