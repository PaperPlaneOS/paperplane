#!/bin/sh
# A test boot's live log (pp_testlog=1 and pp_livelog=1 only): a line a second on GAMES, synced every 2 s, so a hang
# or a forced power-off still shows when it happened and what was waiting. Kernel messages, regulators and the
# display connector are added as they change. The menu starts it.

LIB=${PAPERPLANE_LIB:-/lib/paperplane}
. "$LIB/common.sh"

TMP=$RUN_DIR/livelog
kmsg_seen=0
regs_last=
drm_last=
tick=0

irq_counts() {
    awk '
        { n = 0; for (i = 2; i <= NF && $i ~ /^[0-9]+$/; i++) n += $i }
        /lcd-controller/ { tcon += n }
        /PEK/ { pek += n }
        /sunxi_pio|gpio-keys|Key / { keys += n }
        /4020000\.mmc/ { mmc += n }
        END { printf "tcon=%d pek=%d keys=%d mmc0=%d", tcon, pek, keys, mmc }
    ' "$PROC/interrupts" 2>/dev/null
}

frontend_state() {
    local pid st wc
    read_first_line "$RUN_DIR/frontend.pid"
    pid=$LINE
    if [ -z "$pid" ] || [ ! -r "$PROC/$pid/stat" ]; then
        printf 'menu=none'
        return
    fi
    st=$(awk '{ sub(/^.*\) /, ""); print $1 }' "$PROC/$pid/stat" 2>/dev/null)
    read_first_line "$PROC/$pid/wchan"
    wc=${LINE:-0}
    printf 'menu=%s:%s' "${st:-?}" "$wc"
}

# Tasks in D state (waiting on I/O or a driver), as tid:comm:wchan.
blocked() {
    local t out
    out=
    for t in $(awk '{ s = $0; sub(/^.*\) /, "", s); if (substr(s, 1, 1) == "D") {
                   match($0, /\(.*\)/); c = substr($0, RSTART + 1, RLENGTH - 2); gsub(/[ :]/, "_", c); print $1 ":" c } }' \
                 "$PROC"/[0-9]*/task/[0-9]*/stat 2>/dev/null); do
        read_first_line "$PROC/${t%%:*}/wchan"
        out="$out $t:$LINE"
    done
    printf 'D=[%s]' "${out# }"
}

regulators() {
    local r name state out
    out=
    for r in "$SYS"/class/regulator/regulator.*; do
        read_first_line "$r/name"; name=$LINE
        read_first_line "$r/state"; state=$LINE
        out="$out $name=${state:-?}"
    done
    printf '%s' "${out# }"
}

connectors() {
    local c out s e d
    out=
    for c in "$SYS"/class/drm/card*-*; do
        [ -e "$c/status" ] || continue
        read_first_line "$c/status"; s=$LINE
        read_first_line "$c/enabled"; e=$LINE
        read_first_line "$c/dpms"; d=$LINE
        out="$out ${c##*/}=$s,$e,$d"
    done
    printf '%s' "${out# }"
}

# One second's lines, appended to FILE; synced every other pass.
livelog_pass() {
    uptime_now
    read_first_line "$PROC/loadavg"
    {
        printf 'T %s load=%s %s %s %s\n' "$UPTIME_NOW" "${LINE%% *}" "$(frontend_state)" "$(irq_counts)" "$(blocked)"
        if [ $(( tick % 5 )) = 0 ]; then
            s=$(regulators)
            [ "$s" = "$regs_last" ] || { printf 'R %s %s\n' "$UPTIME_NOW" "$s"; regs_last=$s; }
            s=$(connectors)
            [ "$s" = "$drm_last" ] || { printf 'C %s %s\n' "$UPTIME_NOW" "$s"; drm_last=$s; }
        fi
        if dmesg 2>/dev/null >"$TMP"; then
            total=$(wc -l <"$TMP")
            [ "$total" -gt "$kmsg_seen" ] && tail -n $(( total - kmsg_seen )) "$TMP" | sed 's/^/K /'
            kmsg_seen=$total
        fi
    } >>"$FILE" 2>/dev/null
    [ $(( tick % 2 )) = 1 ] && sync "$FILE" 2>/dev/null
    tick=$(( tick + 1 ))
}

[ -n "${LIVELOG_SOURCE_ONLY:-}" ] && return 0

testlog_on || exit 0
read_first_line "$PROC/cmdline"
case " $LINE " in *" pp_livelog=1 "*) ;; *) exit 0 ;; esac
# Once per boot, even if the menu starts again.
mkdir "$RUN_DIR/livelog.started" 2>/dev/null || exit 0

# GAMES mounted and the log number taken, both by the menu after its first frame.
tries=0
while [ "$tries" -lt 60 ]; do
    grep -q " /mnt/games vfat rw," "$PROC/mounts" 2>/dev/null && [ -s "$RUN_DIR/log_no" ] && break
    tries=$(( tries + 1 ))
    sleep 0.5
done
read_first_line "$RUN_DIR/log_no"
n=${LINE%%[!0-9]*}
[ -n "$n" ] || n=0
DIR=$GAMES_MNT/PaperPlane/logs
mkdir -p "$DIR" 2>/dev/null
FILE=$DIR/$(printf 'live-%05d.txt' "$n")

kmsg_seen=$(dmesg 2>/dev/null | wc -l)
{
    uptime_now
    printf 'livelog start uptime=%s file=%s\n' "$UPTIME_NOW" "${FILE##*/}"
} >>"$FILE"
while :; do
    livelog_pass
    sleep 1
done
