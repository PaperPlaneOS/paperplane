#!/bin/sh
# ppsample.sh: one line a second about a running game, for measuring. Copy it to the device over SSH and run it while
# playing:
#
#   scp -o User=root tools/device/ppsample.sh <address>:/tmp/
#   ssh -l root <address> sh /tmp/ppsample.sh [-o FILE] [-n NAME] [-s SECONDS] [-p]
#
#   -o FILE     also write the lines to FILE (default /mnt/games/PaperPlane/logs/sample-<uptime>.txt;
#               -o - for stdout only); lines are added to the end of an existing file
#   -n NAME     the process to follow, by its name in /proc/PID/comm (default retroarch)
#   -s SECONDS  stop after this long (default: until Ctrl-C)
#   -p          GPU busy on Panfrost: turns the driver's job timing on while it runs (put back at the
#               end); it adds a timestamp read per GPU job, so it is off unless asked for
#
# Each line is key=value words: t, up, cpu_mhz, cpu_max, cpuN (busy %), gpu_mhz, gpu_max, gpu_atmax, gpu_trans,
# gpu_frag and gpu_vt (-p), gpu_busy (a Mali utilisation file), temp.<zone>, audio_state and audio_fill_ms (near 0
# or XRUN: sound is starving), pid, proc, threads and self (CPU, % of one core). "# ppsample ..." lines record what
# was found. tools/device/ppsample_report.py summarises a file on the host.
#
# GPU busy with -p is each engine's job time from /proc/PID/fdinfo, summed over every Panfrost file of the process
# (Mesa opens the GPU twice); a job queued behind another counts from its queueing, so it can pass 100.
#
# The loop uses builtins only and waits with a timed read on a FIFO, so no process starts per sample. POSIX sh plus
# BusyBox ash's read -t. PPSAMPLE_ROOT (host tests only) is put in front of /sys and the fdinfo folder.

OUT=
NAME=retroarch
SECS=0
PROF=0
while [ "$#" -gt 0 ]; do
    case $1 in
        -o) OUT=$2; shift 2 ;;
        -n) NAME=$2; shift 2 ;;
        -s) SECS=$2; shift 2 ;;
        -p) PROF=1; shift ;;
        *) printf 'usage: %s [-o FILE] [-n NAME] [-s SECONDS] [-p]\n' "$0" >&2; exit 2 ;;
    esac
done
case $SECS in ''|*[!0-9]*) SECS=0 ;; esac

R=${PPSAMPLE_ROOT:-}
S=$R/sys
TICK=100 # USER_HZ on arm64: /proc's times are in hundredths of a second

uptime_cs() {
    local s i f
    read -r s _ </proc/uptime
    i=${s%%.*}
    f=${s#*.}
    UP_S=$s
    UP_CS=$(( i * 100 + ${f#0} ))
}

uptime_cs
START_CS=$UP_CS
if [ -z "$OUT" ]; then
    OUT=/mnt/games/PaperPlane/logs/sample-${UP_S%%.*}.txt
    [ -d /mnt/games/PaperPlane/logs ] || OUT=/tmp/sample-${UP_S%%.*}.txt
fi
[ "$OUT" = - ] && OUT=

# The wait: a FIFO held open both ways, so a read on it only ever times out.
FIFO=/tmp/ppsample.$$
mkfifo "$FIFO" || exit 1
exec 3<>"$FIFO"
rm -f "$FIFO"

# Panfrost's job timing, only with -p, put back at exit.
PROF_FILE=
PROF_WAS=
if [ "$PROF" = 1 ]; then
    for f in "$S"/bus/platform/drivers/panfrost/*/profiling; do
        [ -w "$f" ] || continue
        PROF_FILE=$f
        read -r PROF_WAS <"$f"
        printf '1\n' >"$f"
    done
    [ -n "$PROF_FILE" ] || printf 'no Panfrost profiling file: no gpu_frag or gpu_vt\n' >&2
fi
finish() {
    [ -n "$PROF_FILE" ] && printf '%s\n' "${PROF_WAS:-0}" >"$PROF_FILE"
    exit 0
}
trap finish INT TERM HUP

# The GPU's devfreq folder (the V4's ff400000.gpu, the RG SP's 1800000.gpu) and the V4's Mali
# utilisation file.
GPU_DF=
for d in "$S"/class/devfreq/*gpu*; do [ -r "$d/cur_freq" ] && GPU_DF=$d && break; done
GPU_UTIL=
for f in "$S"/devices/platform/*.gpu/utilisation; do [ -r "$f" ] && GPU_UTIL=$f && break; done
CPUFREQ=$S/devices/system/cpu/cpu0/cpufreq

# The playback status file of the first card's first PCM, if the kernel has it.
PCM=
for f in /proc/asound/card*/pcm*p/sub0/status; do [ -r "$f" ] && PCM=$f && break; done

find_pid() {
    local d c
    PID=
    for d in /proc/[0-9]*; do
        c=
        read -r c 2>/dev/null <"$d/comm" || continue
        if [ "$c" = "$NAME" ]; then PID=${d#/proc/}; return 0; fi
    done
    return 1
}

# Busy hundredths of each core since the last call: CPUS="cpu0=NN cpu1=NN ...".
cpu_cores() {
    local name u n s i w q sq rest busy all pb pa
    CPUS=
    while read -r name u n s i w q sq rest; do
        case $name in cpu[0-9]*) ;; *) continue ;; esac
        busy=$(( u + n + s + q + sq ))
        all=$(( busy + i + w ))
        eval "pb=\${CB_$name:-}; pa=\${CA_$name:-}"
        eval "CB_$name=$busy; CA_$name=$all"
        if [ -n "$pa" ] && [ "$all" -gt "$pa" ]; then
            CPUS="$CPUS $name=$(( (busy - pb) * 100 / (all - pa) ))"
        fi
    done </proc/stat
}

# KEY: a thread name with its spaces and the line's separators as _. No fork.
clean_name() {
    local IFS w
    IFS=' :,=|@'
    KEY=
    set -f
    for w in $1; do KEY=${KEY:+${KEY}_}$w; done
    set +f
    KEY=${KEY:-_}
}

# From /proc/PID/task/*/stat: each thread's ticks since the last sample. THREADS, PROC_T.
threads() {
    local t line comm rest tid ticks prev d cpu out key seen
    THREADS=
    PROC_T=0
    seen=" "
    for t in /proc/$PID/task/[0-9]*; do
        line=
        IFS= read -r line 2>/dev/null <"$t/stat" || continue
        tid=${t##*/}
        comm=${line#*(}
        comm=${comm%)*}
        rest=${line##*) }
        # shellcheck disable=SC2086
        set -- $rest
        ticks=$(( ${12} + ${13} ))
        cpu=${37:-?}
        eval "prev=\${TT_$tid:-}"
        eval "TT_$tid=$ticks"
        [ -n "$prev" ] || continue
        d=$(( ticks - prev ))
        PROC_T=$(( PROC_T + d ))
        clean_name "$comm"
        key=$KEY
        case $seen in *" $key "*) key=$key/$tid ;; esac
        seen="$seen$key "
        THREADS="$THREADS $(( d * 1000000 / (DT_CS * TICK) ))|$key@$cpu"
    done
}

# Sorted "name:pct@core,..." from THREADS ("hundredths-of-%|name@core" words), highest first, by
# a simple insertion sort in the shell.
sort_threads() {
    local w out a b ins done_ x
    SORTED=
    for w in $THREADS; do
        a=${w%%|*}
        ins=
        done_=0
        for x in $SORTED; do
            b=${x%%|*}
            if [ "$done_" = 0 ] && [ "$a" -gt "$b" ]; then ins="$ins $w"; done_=1; fi
            ins="$ins $x"
        done
        [ "$done_" = 0 ] && ins="$ins $w"
        SORTED=$ins
    done
    out=
    for x in $SORTED; do
        a=${x%%|*}
        b=${x#*|}
        out="$out,${b%@*}:$(( a / 100 )).$(( a % 100 / 10 ))@${b##*@}"
    done
    THREADS=${out#,}
}

# The process's Panfrost DRM files, one per drm-client-id (dup'd descriptors share one):
# GPU_FILES="fdinfo-path=client-id ...". Read again every 10 samples and whenever one stops
# answering, so a file opened later is found.
GPU_FILES=
GPU_SIG=
gpu_scan() {
    local f k v rest drv id ids
    GPU_FILES=
    ids=" "
    for f in "$R"/proc/"$PID"/fdinfo/[0-9]*; do
        drv=
        id=
        while read -r k v rest; do
            case $k in
                drm-driver:) drv=$v ;;
                drm-client-id:) id=$v ;;
            esac
        done 2>/dev/null <"$f"
        [ "$drv" = panfrost ] && [ -n "$id" ] || continue
        case $ids in *" $id "*) continue ;; esac
        ids="$ids$id "
        GPU_FILES="$GPU_FILES $f=$id"
    done
    if [ "$ids" != "$GPU_SIG" ]; then
        f=${ids# }
        emit "# ppsample gpu_files t=$(( (UP_CS - START_CS) / 100 )) pid=$PID clients=${f% }"
        GPU_SIG=$ids
        PREV_FRAG=
    fi
}

# Engine nanoseconds over the files: FRAG_NS, VT_NS ("" when a file stops answering as itself).
gpu_engines() {
    local w f id k v rest drv cid fr vt
    FRAG_NS=0
    VT_NS=0
    for w in $GPU_FILES; do
        f=${w%=*}
        id=${w##*=}
        drv=; cid=; fr=; vt=
        while read -r k v rest; do
            case $k in
                drm-driver:) drv=$v ;;
                drm-client-id:) cid=$v ;;
                drm-engine-fragment:) fr=$v ;;
                drm-engine-vertex-tiler:) vt=$v ;;
            esac
        done 2>/dev/null <"$f"
        if [ "$drv" != panfrost ] || [ "$cid" != "$id" ]; then
            FRAG_NS=
            RESCAN=1
            return
        fi
        case $fr$vt in ''|*[!0-9]*) FRAG_NS=; return ;; esac
        FRAG_NS=$(( FRAG_NS + fr ))
        VT_NS=$(( VT_NS + vt ))
    done
}

# devfreq's trans_stat (drivers/devfreq/devfreq.c trans_stat_show): rows "[*] <Hz>: <counts...>
# <ms>", then "Total transition : <n>". GPU_TR: the total; GPU_AT: ms at GPU_MAX_HZ since the
# last call ("" the first time or when the step changed).
gpu_stat() {
    local line f ms prev
    GPU_TR=
    GPU_AT=
    set -f
    while IFS= read -r line; do
        # shellcheck disable=SC2086
        set -- $line
        [ "$1" = '*' ] && shift
        case $1 in
            Total) GPU_TR=${4:-} ;;
            *[0-9]:)
                f=${1%:}
                case $f in *[!0-9]*) continue ;; esac
                eval "ms=\${$#}"
                case $ms in ''|*[!0-9]*) continue ;; esac
                eval "prev=\${TS_$f:-}"
                eval "TS_$f=$ms"
                [ "$f" = "$GPU_MAX_HZ" ] && [ -n "$prev" ] && [ "$f" = "$GPU_MAX_PREV" ] &&
                    GPU_AT=$(( ms - prev ))
                ;;
        esac
    done 2>/dev/null <"$GPU_DF/trans_stat"
    set +f
    GPU_MAX_PREV=$GPU_MAX_HZ
}

self_ticks() {
    local line
    read -r line </proc/$$/stat
    set -- ${line##*) }
    SELF_T=$(( ${12} + ${13} ))
}

emit() {
    printf '%s\n' "$1"
    [ -n "$OUT" ] && printf '%s\n' "$1" >>"$OUT"
}

# Tenths: "12.3" from a count of tenths.
tenths() {
    TENTHS=$(( $1 / 10 )).$(( $1 % 10 ))
}

emit "# ppsample start up=$UP_S name=$NAME gpu_devfreq=${GPU_DF:-none} gpu_util=${GPU_UTIL:-none} profiling=${PROF_FILE:-off} pcm=${PCM:-none}"
if [ -n "$GPU_DF" ]; then
    gov=; poll=; avail=; mx=
    read -r gov 2>/dev/null <"$GPU_DF/governor"
    read -r poll 2>/dev/null <"$GPU_DF/polling_interval"
    read -r avail 2>/dev/null <"$GPU_DF/available_frequencies"
    read -r mx 2>/dev/null <"$GPU_DF/max_freq"
    tab=
    for f in $avail; do tab="$tab,$(( f / 1000000 ))"; done
    info="# ppsample gpu governor=${gov:-?} polling_ms=${poll:-?} steps_mhz=${tab#,} max_mhz=$(( ${mx:-0} / 1000000 ))"
    # simple_ondemand's thresholds are compiled in, not in sysfs: Panfrost's own (Linux 7.2
    # panfrost_devfreq.c: upthreshold 45, downdifferential 5). Above 45% busy in a polling period
    # it goes to the top step; above 40% it stays; below, it picks the step for about 42.5%.
    if [ -e "$S/bus/platform/drivers/panfrost/${GPU_DF##*/}" ] && [ "$gov" = simple_ondemand ]; then
        info="$info upthreshold=45 downdifferential=5 thresholds_from=panfrost_devfreq.c"
    fi
    emit "$info"
fi
if [ -r "$CPUFREQ/scaling_governor" ]; then
    gov=; avail=; mx=; rel=
    read -r gov 2>/dev/null <"$CPUFREQ/scaling_governor"
    read -r avail 2>/dev/null <"$CPUFREQ/scaling_available_frequencies"
    read -r mx 2>/dev/null <"$CPUFREQ/scaling_max_freq"
    read -r rel 2>/dev/null <"$CPUFREQ/related_cpus"
    tab=
    for f in $avail; do tab="$tab,$(( f / 1000 ))"; done
    cpus=
    for f in $rel; do cpus="$cpus,$f"; done
    emit "# ppsample cpu governor=${gov:-?} cpus=${cpus#,} steps_mhz=${tab#,} max_mhz=$(( ${mx:-0} / 1000 ))"
fi
self_ticks; SELF0=$SELF_T; SELF_PREV=$SELF_T
PREV_CS=$UP_CS
PREV_TRANS=
PREV_FRAG=
PREV_VT=
GPU_MAX_HZ=
GPU_MAX_PREV=
RESCAN=1
N=0
cpu_cores
if [ -n "$GPU_DF" ]; then
    read -r GPU_MAX_HZ 2>/dev/null <"$GPU_DF/max_freq"
    gpu_stat
fi
PID=
next=$(( START_CS + 100 ))
while :; do
    # Until the next whole second from the start, then sample.
    uptime_cs
    left=$(( next - UP_CS ))
    if [ "$left" -gt 0 ]; then
        read -r -t "$(( left / 100 )).$(( left % 100 / 10 ))$(( left % 10 ))" _ <&3
    fi
    next=$(( next + 100 ))
    N=$(( N + 1 ))
    uptime_cs
    DT_CS=$(( UP_CS - PREV_CS ))
    [ "$DT_CS" -gt 0 ] || DT_CS=1
    PREV_CS=$UP_CS
    line="t=$(( (UP_CS - START_CS) / 100 )) up=$UP_S"
    read -r f 2>/dev/null <"$CPUFREQ/scaling_cur_freq" && line="$line cpu_mhz=$(( f / 1000 ))"
    read -r f 2>/dev/null <"$CPUFREQ/scaling_max_freq" && line="$line cpu_max=$(( f / 1000 ))"
    cpu_cores
    line="$line$CPUS"
    if [ -n "$GPU_DF" ]; then
        read -r f 2>/dev/null <"$GPU_DF/cur_freq" && line="$line gpu_mhz=$(( f / 1000000 ))"
        GPU_MAX_HZ=
        read -r GPU_MAX_HZ 2>/dev/null <"$GPU_DF/max_freq" && line="$line gpu_max=$(( GPU_MAX_HZ / 1000000 ))"
        gpu_stat
        if [ -n "$GPU_AT" ]; then
            # trans_stat counts whole jiffies, so a second can read a little over 100.
            f=$(( GPU_AT * 10 / DT_CS ))
            [ "$f" -gt 100 ] && f=100
            line="$line gpu_atmax=$f"
        fi
        case $GPU_TR in ''|*[!0-9]*) ;; *)
            [ -n "$PREV_TRANS" ] && line="$line gpu_trans=$(( GPU_TR - PREV_TRANS ))"
            PREV_TRANS=$GPU_TR ;;
        esac
    fi
    busy=-
    if [ -n "$GPU_UTIL" ]; then
        read -r busy 2>/dev/null <"$GPU_UTIL" || busy=-
    fi
    for z in "$S"/class/thermal/thermal_zone*; do
        read -r ty 2>/dev/null <"$z/type" || continue
        read -r tc 2>/dev/null <"$z/temp" || continue
        case $tc in ''|*[!0-9-]*) continue ;; esac
        line="$line temp.$ty=$(( tc / 1000 )).$(( (tc % 1000) / 100 ))"
    done
    if [ -n "$PCM" ]; then
        # sound/core/pcm.c: "state: RUNNING" and "delay       : 1234" (frames still to be heard)
        # in status; "rate: 48000 (48000/1)" in hw_params while the device is open.
        st=; dl=; rate=
        while read -r k v rest; do
            case $k in
                state:) st=$v ;;
                delay) dl=$rest ;;
            esac
        done 2>/dev/null <"$PCM"
        while read -r k v rest; do
            [ "$k" = rate: ] && rate=$v
        done 2>/dev/null <"${PCM%/status}/hw_params"
        line="$line audio_state=${st:-closed}"
        case $dl in ''|*[!0-9]*) dl= ;; esac
        case $rate in ''|*[!0-9]*|0) rate= ;; esac
        [ -n "$dl" ] && [ -n "$rate" ] && line="$line audio_fill_ms=$(( dl * 1000 / rate ))"
    fi
    if [ -z "$PID" ] || [ ! -d "/proc/$PID" ]; then
        PID=
        GPU_FILES=
        GPU_SIG=
        PREV_FRAG=
        RESCAN=1
        find_pid
    fi
    if [ -n "$PID" ]; then
        threads
        sort_threads
        line="$line pid=$PID proc=$(( PROC_T * 100 * 100 / DT_CS / TICK ))"
        if [ -n "$PROF_FILE" ]; then
            if [ "$RESCAN" = 1 ] || [ -z "$GPU_FILES" ] || [ $(( N % 10 )) = 0 ]; then gpu_scan; fi
            RESCAN=0
            gpu_engines
            if [ "$RESCAN" = 1 ]; then gpu_scan; RESCAN=0; gpu_engines; fi
            if [ -n "$GPU_FILES" ] && [ -n "$FRAG_NS" ]; then
                if [ -n "$PREV_FRAG" ] && [ "$FRAG_NS" -ge "$PREV_FRAG" ] && [ "$VT_NS" -ge "$PREV_VT" ]; then
                    # ns over the interval as tenths of a percent: ns * 1000 / (DT_CS * 10^7).
                    tenths $(( (FRAG_NS - PREV_FRAG) / (DT_CS * 10000) ))
                    line="$line gpu_frag=$TENTHS"
                    tenths $(( (VT_NS - PREV_VT) / (DT_CS * 10000) ))
                    line="$line gpu_vt=$TENTHS"
                fi
                PREV_FRAG=$FRAG_NS
                PREV_VT=$VT_NS
            else
                PREV_FRAG=
            fi
        fi
        line="$line gpu_busy=$busy threads=${THREADS:--}"
    else
        line="$line gpu_busy=$busy pid=none"
    fi
    self_ticks
    line="$line self=$(( (SELF_T - SELF_PREV) * 100 * 100 / DT_CS / TICK ))"
    SELF_PREV=$SELF_T
    emit "$line"
    if [ "$SECS" -gt 0 ] && [ $(( (UP_CS - START_CS) / 100 )) -ge "$SECS" ]; then
        emit "# ppsample end seconds=$(( (UP_CS - START_CS) / 100 )) self_ticks=$(( SELF_T - SELF0 ))"
        finish
    fi
done
