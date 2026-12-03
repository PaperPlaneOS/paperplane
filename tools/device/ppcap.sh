#!/bin/sh
# ppcap.sh: a temporary cap on the CPU or GPU clock, for measuring. Copy it to the device over SSH and run it as root:
#
#   scp -o User=root tools/device/ppcap.sh <address>:/tmp/
#   ssh -l root <address> sh /tmp/ppcap.sh show
#
# It writes only the GPU's devfreq max_freq and the CPU's scaling_max_freq, each with a step from the device's own
# table, and nothing persists: a restart puts both back. POSIX sh, BusyBox. PPCAP_ROOT (host tests only) is put in
# front of /sys.

S=${PPCAP_ROOT:-}/sys

usage() {
    cat >&2 <<'EOF'
usage: ppcap.sh show | gpu MHZ | cpu MHZ | reset
  show      CPU and GPU: clock now, lowest and highest allowed, governor, the steps
  gpu MHZ   highest GPU clock = MHZ, one of the GPU's steps
  cpu MHZ   highest CPU clock = MHZ, one of the CPU's steps
  reset     both back to the top of their tables
Lowers the highest clock only; never the lowest clock, voltages or governors.
Nothing is saved: a restart or power-off puts everything back.
EOF
    exit 2
}

# The GPU's devfreq folder with a list of steps; the CPU's policies with theirs.
GPU_DF=
for d in "$S"/class/devfreq/*gpu*; do
    [ -r "$d/available_frequencies" ] && [ -e "$d/max_freq" ] && GPU_DF=$d && break
done
POLICIES=
for d in "$S"/devices/system/cpu/cpufreq/policy*; do
    [ -r "$d/scaling_available_frequencies" ] && [ -e "$d/scaling_max_freq" ] && POLICIES="$POLICIES $d"
done

rd() { # rd FILE: its first line, or "?"
    local v
    v=
    read -r v 2>/dev/null <"$1"
    printf '%s' "${v:-?}"
}

mhz_list() { # mhz_list DIVISOR VALUES...: "420 456 ..." (each value / DIVISOR)
    local div out v
    div=$1
    shift
    out=
    for v in "$@"; do out="$out $(( v / div ))"; done
    printf '%s' "${out# }"
}

mhz() { # mhz DIVISOR VALUE: VALUE / DIVISOR, or "?"
    case $2 in ''|*[!0-9]*) printf '?' ;; *) printf '%s' "$(( $2 / $1 ))" ;; esac
}

# pick DIVISOR MHZ VALUES...: PICK = the value equal to MHZ (after / DIVISOR); TOP = the highest.
pick() {
    local div want v
    div=$1
    want=$2
    shift 2
    PICK=
    TOP=
    for v in "$@"; do
        case $v in ''|*[!0-9]*) continue ;; esac
        [ -z "$TOP" ] || [ "$v" -gt "$TOP" ] && TOP=$v
        [ "$(( v / div ))" = "$want" ] && PICK=$v
    done
}

put() { # put FILE VALUE
    if ! printf '%s\n' "$2" 2>/dev/null >"$1"; then
        printf 'could not write %s (root needed)\n' "$1" >&2
        exit 1
    fi
}

show_gpu() {
    if [ -z "$GPU_DF" ]; then
        printf 'GPU: no devfreq device with steps\n'
        return
    fi
    set -- $(rd "$GPU_DF/available_frequencies")
    printf 'GPU %s\n' "${GPU_DF##*/}"
    printf '  governor  %s\n' "$(rd "$GPU_DF/governor")"
    printf '  now       %s MHz\n' "$(mhz 1000000 "$(rd "$GPU_DF/cur_freq")")"
    printf '  lowest    %s MHz\n' "$(mhz 1000000 "$(rd "$GPU_DF/min_freq")")"
    printf '  highest   %s MHz\n' "$(mhz 1000000 "$(rd "$GPU_DF/max_freq")")"
    printf '  steps     %s MHz\n' "$(mhz_list 1000000 "$@")"
}

show_cpu() {
    local p
    if [ -z "$POLICIES" ]; then
        printf 'CPU: no cpufreq policy with steps\n'
        return
    fi
    for p in $POLICIES; do
        set -- $(rd "$p/scaling_available_frequencies")
        printf 'CPU %s (cores %s)\n' "${p##*/}" "$(rd "$p/related_cpus")"
        printf '  governor  %s\n' "$(rd "$p/scaling_governor")"
        printf '  now       %s MHz\n' "$(mhz 1000 "$(rd "$p/scaling_cur_freq")")"
        printf '  lowest    %s MHz\n' "$(mhz 1000 "$(rd "$p/scaling_min_freq")")"
        printf '  highest   %s MHz\n' "$(mhz 1000 "$(rd "$p/scaling_max_freq")")"
        printf '  steps     %s MHz\n' "$(mhz_list 1000 "$@")"
    done
}

cap_gpu() { # cap_gpu MHZ, or "top"
    [ -n "$GPU_DF" ] || { printf 'GPU: no devfreq device with steps\n' >&2; exit 1; }
    # shellcheck disable=SC2046
    pick 1000000 "$1" $(rd "$GPU_DF/available_frequencies")
    [ "$1" = top ] && PICK=$TOP
    if [ -z "$PICK" ]; then
        printf 'GPU: %s MHz is not a step; steps: %s MHz\n' "$1" \
            "$(mhz_list 1000000 $(rd "$GPU_DF/available_frequencies"))" >&2
        exit 1
    fi
    put "$GPU_DF/max_freq" "$PICK"
    printf 'GPU highest: %s MHz (asked %s MHz)\n' "$(mhz 1000000 "$(rd "$GPU_DF/max_freq")")" \
        "$(( PICK / 1000000 ))"
}

cap_cpu() { # cap_cpu MHZ, or "top"
    local p
    [ -n "$POLICIES" ] || { printf 'CPU: no cpufreq policy with steps\n' >&2; exit 1; }
    # Check every policy first, then write: all or nothing.
    for p in $POLICIES; do
        # shellcheck disable=SC2046
        pick 1000 "$1" $(rd "$p/scaling_available_frequencies")
        [ "$1" = top ] && PICK=$TOP
        if [ -z "$PICK" ]; then
            printf 'CPU %s: %s MHz is not a step; steps: %s MHz\n' "${p##*/}" "$1" \
                "$(mhz_list 1000 $(rd "$p/scaling_available_frequencies"))" >&2
            exit 1
        fi
    done
    for p in $POLICIES; do
        # shellcheck disable=SC2046
        pick 1000 "$1" $(rd "$p/scaling_available_frequencies")
        [ "$1" = top ] && PICK=$TOP
        put "$p/scaling_max_freq" "$PICK"
        printf 'CPU %s highest: %s MHz (asked %s MHz)\n' "${p##*/}" \
            "$(mhz 1000 "$(rd "$p/scaling_max_freq")")" "$(( PICK / 1000 ))"
    done
}

num() { case $1 in ''|*[!0-9]*) usage ;; esac; }

case ${1:-} in
    show) [ "$#" = 1 ] || usage; show_cpu; show_gpu ;;
    gpu) [ "$#" = 2 ] || usage; num "$2"; cap_gpu "$2" ;;
    cpu) [ "$#" = 2 ] || usage; num "$2"; cap_cpu "$2" ;;
    reset)
        [ "$#" = 1 ] || usage
        [ -n "$POLICIES" ] && cap_cpu top
        [ -n "$GPU_DF" ] && cap_gpu top
        [ -n "$POLICIES$GPU_DF" ] || { printf 'nothing to reset\n' >&2; exit 1; }
        ;;
    *) usage ;;
esac
