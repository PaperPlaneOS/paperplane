# Shared helpers, sourced by every PaperPlane script. POSIX sh plus `local`.
# Nothing here may fork on the first-frame path, and no arithmetic may run on
# unvalidated text: in ash an arithmetic syntax error ends the shell.

PATH=${PAPERPLANE_PATH:-/sbin:/bin}
export PATH

# Tests point these at a fixture tree. They are unset on the device.
PAPERPLANE_ROOT=${PAPERPLANE_ROOT:-}
LIB=${PAPERPLANE_LIB:-/lib/paperplane}
BUSYBOX=${PAPERPLANE_BUSYBOX:-/bin/busybox}
BUILD_ID_FILE=${PAPERPLANE_BUILD_ID_FILE:-/etc/paperplane-build-id}

PROC=$PAPERPLANE_ROOT/proc
SYS=$PAPERPLANE_ROOT/sys
DEV=$PAPERPLANE_ROOT/dev
RUN_DIR=$PAPERPLANE_ROOT/run/paperplane
BOOT_MNT=$PAPERPLANE_ROOT/run/paperplane-boot
GAMES_MNT=$PAPERPLANE_ROOT/mnt/games
TTY=$DEV/tty1
FRONTEND_ROOT=${PAPERPLANE_FRONTENDS:-$PAPERPLANE_ROOT/frontend}
MODULES_LIST=${PAPERPLANE_MODULES_LIST:-$PAPERPLANE_ROOT/etc/paperplane-modules}
# Present only in images for a device with Wi-Fi (the device data's wireless section).
WIFI_DEVICE_CONF=${PPWIFI_DEVICE_CONF:-$PAPERPLANE_ROOT/etc/ppwifi/device.conf}

INPUT_FIFO=$RUN_DIR/input.fifo
LOG_FIFO=$RUN_DIR/log.fifo
LOG_LOCK=$RUN_DIR/log.lock
# A frontend writes poweroff, reboot or menu here and exits.
REQUEST_FILE=$RUN_DIR/frontend_request
FRONTEND_PID_FILE=$RUN_DIR/frontend.pid
FRONTEND_LOG=$RUN_DIR/frontend.log
# A frontend exits with this after writing why to FRONTEND_REASON: do not retry.
FRONTEND_CANNOT_START=78
FRONTEND_REASON=$RUN_DIR/frontend_reason

# The device's facts, PP_KEY='value' lines the builder writes from devices/<name>/device.json, and
# its optional hooks, pp_dev_* functions from devices/<name>/hooks.sh. device_facts sources both
# once per process, no fork; never on the way to a frontend's first frame. A fact is read as
# ${PP_X:-<off, none or empty>}; a hook is called only if `command -v` finds it.
DEVICE_FACTS=${PAPERPLANE_DEVICE_FACTS:-$PAPERPLANE_ROOT/etc/paperplane-device}
DEVICE_HOOKS=${PAPERPLANE_DEVICE_HOOKS:-$LIB/device-hooks.sh}
PP_FACTS_READ=
device_facts() {
    [ -n "${PP_FACTS_READ:-}" ] && return 0
    PP_FACTS_READ=1
    [ -r "$DEVICE_FACTS" ] && . "$DEVICE_FACTS"
    [ -r "$DEVICE_HOOKS" ] && . "$DEVICE_HOOKS"
    return 0
}

TAB='	'

is_uint() {
    case $1 in
        ''|*[!0-9]*) return 1 ;;
    esac
    return 0
}

# read_first_line FILE: sets LINE, empty if unreadable. No fork.
read_first_line() {
    LINE=
    if [ -r "$1" ]; then
        IFS= read -r LINE <"$1" || :
    fi
    return 0
}

# read_first_of DIR NAME...: LINE from the first DIR/NAME that exists, else empty. No fork.
read_first_of() {
    local dir f
    dir=$1
    shift
    LINE=
    for f in "$@"; do
        if [ -e "$dir/$f" ]; then
            read_first_line "$dir/$f"
            return 0
        fi
    done
    return 0
}

# Sets UPTIME_NOW to the first /proc/uptime field. Empty if unreadable.
uptime_now() {
    UPTIME_NOW=
    read -r UPTIME_NOW _ <"$PROC/uptime" 2>/dev/null || :
}

# to_ms SECONDS: sets MS from "273.48" or "273.628816" (milliseconds, truncated), empty if it
# is not a number. Leading zeros are taken off, since ash reads them as octal. No fork.
to_ms() {
    local s f
    MS=
    s=${1%%.*}
    f=${1#*.}
    [ "$f" = "$1" ] && f=
    f=${f}000
    f=${f%"${f#???}"}
    while [ "${f#0}" != "$f" ]; do f=${f#0}; done
    is_uint "$s" && [ "${#s}" -le 9 ] || return 0
    is_uint "${f:-0}" || return 0
    MS=$(( s * 1000 + ${f:-0} ))
}

# kmsg TEXT: one line in the kernel log, at the default level; the console level (1, boot.sh) keeps it off the
# screen. pstore keeps it for the next boot only in the reboot test.
KMSG=$DEV/kmsg
kmsg() {
    printf '%s\n' "$*" >>"$KMSG" 2>/dev/null
}

# mark NAME: records the current uptime under NAME, once per boot.
mark() {
    [ -e "$RUN_DIR/$1" ] && return 0
    uptime_now
    printf '%s\n' "$UPTIME_NOW" >"$RUN_DIR/$1" 2>/dev/null
}

is_mounted() {
    local m_dev m_path m_rest
    [ -r "$PROC/mounts" ] || return 1
    while read -r m_dev m_path m_rest; do
        [ "$m_path" = "$1" ] && return 0
    done <"$PROC/mounts"
    return 1
}

note() {
    printf '%s\n' "$*" >>"$RUN_DIR/notes" 2>/dev/null
}

# card_partition N: sets PART_DEV to partition N of the card that holds root=,
# which is /dev/mmcblk0p2 on the kernel command line. No fork.
card_partition() {
    local word root
    PART_DEV=
    read_first_line "$PROC/cmdline"
    for word in $LINE; do
        case $word in
            root=/dev/*p[0-9]) root=${word#root=}; PART_DEV=${root%p[0-9]}p$1 ;;
        esac
    done
    PART_DEV=$PAPERPLANE_ROOT${PART_DEV:-/dev/mmcblk0p$1}
}

# pp_testlog=1 on the kernel command line makes a test boot: only then,
# or after a failure (record_on below), does logger.sh write the boot record to BOOT and shutdown.sh
# read the power-off or restart state for it. Read once per process, never on the way to a healthy
# boot's first frame. No fork.
TESTLOG_STATE=

# testlog_on: true when the last pp_testlog= word of /proc/cmdline is exactly pp_testlog=1. No fork.
testlog_on() {
    local word
    if [ -z "$TESTLOG_STATE" ]; then
        TESTLOG_STATE=0
        read_first_line "$PROC/cmdline"
        for word in $LINE; do
            case $word in
                pp_testlog=1) TESTLOG_STATE=1 ;;
                pp_testlog=*) TESTLOG_STATE=0 ;;
            esac
        done
    fi
    [ "$TESTLOG_STATE" = 1 ]
}

# A failure writes the boot record on any boot: the failure screen, a
# frontend or the text menu that exited or could not start, a power-off or restart that failed.
# FAILURE_FILE lists what failed, one word a line (init writes its own line itself). From then on
# the logger writes the record as on a test boot, but without the test-only parts. A healthy boot
# never writes it.
FAILURE_FILE=$RUN_DIR/failure

# record_on: true on a test boot, once something failed this boot, or with Diagnostic logs on (logger.sh). No fork.
record_on() {
    testlog_on || [ -e "$FAILURE_FILE" ] || [ -e "$RUN_DIR/diag" ]
}

# failure_mark WHAT: notes a failure; the record follows at the logger's next write. No fork.
failure_mark() {
    printf '%s\n' "$1" >>"$FAILURE_FILE" 2>/dev/null
}

# record_failure WHAT: notes a failure and has the logger write the record now, in the background.
# Called once the failure's text is on the screen, so the record never delays it.
record_failure() {
    failure_mark "$1"
    start_logger_once
    wake_logger "$1"
}

# Sets FRONTEND from the last frontend= word on the command line, empty if none.
# The command line is the setting: reading it needs no mount. No fork.
frontend_from_cmdline() {
    local word
    FRONTEND=
    read_first_line "$PROC/cmdline"
    for word in $LINE; do
        case $word in
            frontend=*) FRONTEND=${word#frontend=} ;;
        esac
    done
}

# The FAT32 game partition. Only a frontend that needs it mounts it, so the text
# menu never depends on it. Recovered by nothing on failure: the caller decides.
# Mounted read-write without "flush" or "sync": fs/fat/file.c fat_file_release()
# waits up to 100 ms per closed file under "flush". Saves reach the card through
# explicit sync calls, shutdown.sh's among them.
# Names without ASCII case, as FAT means them: "utf8,iocharset=ascii" keeps names in UTF-8 and
# folds A-Z for lookups. The kernel's default, iocharset=utf8, has no case mapping, so it let
# "Game.gba" and "GAME.GBA" exist side by side (fs/fat/inode.c warns "filesystem will be case
# sensitive!"; namei_vfat.c vfat_cmpi and dir.c fat_name_match fold through nls_io). Both
# tables are built in (CONFIG_NLS_ASCII=y, CONFIG_NLS_UTF8=y).
mount_games() {
    is_mounted /mnt/games && return 0
    mark t_games_start
    card_partition 3
    mount -t vfat -o rw,noatime,utf8,iocharset=ascii "$PART_DEV" "$GAMES_MNT"
    games_rc=$?
    mark t_games_end
    if [ "$games_rc" -ne 0 ]; then
        note "mount $PART_DEV on /mnt/games failed, rc=$games_rc"
        return 1
    fi
    return 0
}

# fat_marked_dirty N: partition N may be dirty; fatrepair.sh decides.
fat_marked_dirty() {
    local IFS= a b c d e f g h w
    card_partition "$1"
    { read -r -n 22 -d '~' a && read -r -n 2 -d '~' b && read -r -n 12 -d '~' c && read -r -n 1 -d '' d &&
        read -r -n 1 -d '' e && read -r -n 2 -d '~' f && read -r -n 25 -d '~' g && read -r -n 1 -d '' h &&
        read -r -u 3 -n 66 -d '|' w; } 2>/dev/null <"$PART_DEV" 3<"$PART_DEV" || return 1
    case $w in *'~'*) return 0 ;; "$a$b$c$d$e$f$g$h") ;; *) return 0 ;; esac
    [ -z "$b" ] && [ -n "$d$e$f" ] && e=$h
    [ -n "$e" ]
}

# Prints one "eventN<TAB>name" line per event handler in the text of
# /proc/bus/input/devices on stdin. Numbers are never fixed.
parse_input_devices() {
    local pid_line pid_name pid_word
    pid_name=
    while IFS= read -r pid_line; do
        case $pid_line in
            'N: Name="'*)
                pid_name=${pid_line#N: Name=\"}
                pid_name=${pid_name%\"}
                ;;
            'H: Handlers='*)
                for pid_word in ${pid_line#H: Handlers=}; do
                    case $pid_word in
                        event[0-9]*) printf '%s\t%s\n' "$pid_word" "$pid_name" ;;
                    esac
                done
                ;;
        esac
    done
}

# parse_event B1 .. B24: decodes one 24-byte aarch64 struct input_event from
# decimal bytes. Layout: tv_sec u64, tv_usec u64, type u16, code u16, value s32,
# all little-endian. Sets EV_SEC EV_USEC EV_TYPE EV_CODE EV_VALUE. Returns 1
# unless it gets exactly 24 numbers.
parse_event() {
    [ "$#" -eq 24 ] || return 1
    local pe_byte
    for pe_byte in "$@"; do
        is_uint "$pe_byte" || return 1
    done
    EV_SEC=$(( $1 | ($2 << 8) | ($3 << 16) | ($4 << 24) ))
    EV_USEC=$(( $9 | (${10} << 8) | (${11} << 16) | (${12} << 24) ))
    EV_TYPE=$(( ${17} | (${18} << 8) ))
    EV_CODE=$(( ${19} | (${20} << 8) ))
    EV_VALUE=$(( ${21} | (${22} << 8) | (${23} << 16) | (${24} << 24) ))
    if [ "$EV_VALUE" -ge 2147483648 ]; then
        EV_VALUE=$(( EV_VALUE - 4294967296 ))
    fi
    return 0
}

# Sets KEY_NAME. Select, Start, X and Y from the facts (the H700's X sends 308); the rest send one code on every chip.
key_name() {
    case $1 in
        "${PP_KEY_SELECT:-}") KEY_NAME=SELECT ;;
        "${PP_KEY_START:-}") KEY_NAME=START ;;
        "${PP_KEY_X:-}") KEY_NAME=X ;;
        "${PP_KEY_Y:-}") KEY_NAME=Y ;;
        116) KEY_NAME=POWER ;;
        114) KEY_NAME=VOL-DOWN ;;
        115) KEY_NAME=VOL-UP ;;
        304) KEY_NAME=B ;;
        305) KEY_NAME=A ;;
        310) KEY_NAME=L1 ;;
        311) KEY_NAME=R1 ;;
        312) KEY_NAME=L2 ;;
        313) KEY_NAME=R2 ;;
        316) KEY_NAME=MENU ;;
        544) KEY_NAME=DPAD-UP ;;
        545) KEY_NAME=DPAD-DOWN ;;
        546) KEY_NAME=DPAD-LEFT ;;
        547) KEY_NAME=DPAD-RIGHT ;;
        706) KEY_NAME=THUMBL ;;
        707) KEY_NAME=THUMBR ;;
        708) KEY_NAME=F ;;
        *) KEY_NAME=other ;;
    esac
}

# A test image: each entry carries pp_entry= for its boot sequence. No fork.
sequence_card() {
    read_first_line "$PROC/cmdline"
    case " $LINE " in *" pp_entry="*) return 0 ;; esac
    return 1
}

# The SD tuning cache (PP_CAP_SDTUNE), which the logger saves on any boot; pending until saved or
# found unchanged. They read the facts: never before the first frame. No fork.
sdtune_cache() {
    device_facts
    [ "${PP_CAP_SDTUNE:-0}" = 1 ]
}
sdtune_pending() {
    [ ! -e "$RUN_DIR/sdtune.done" ] && sdtune_cache
}

# The panel swap file: U-Boot's pp_panel= word ends flag=<file found>,swap=<swap used>; they differ after a boot with
# Volume Down held, and logger.sh save_panel_swap makes the file follow, once. No fork.
PANEL_SWAP_STATUS=$RUN_DIR/panel_swap
panel_swap_due() {
    [ -e "$PANEL_SWAP_STATUS" ] && return 1
    read_first_line "$PROC/cmdline"
    case "$LINE " in *,flag=0,swap=1\ *|*,flag=1,swap=0\ *) return 0 ;; esac
    return 1
}

# Starts the card logger at most once per boot, in the background: for the record, the SD cache or the panel swap file.
start_logger_once() {
    record_on || sdtune_cache || panel_swap_due || return 0
    mkdir "$RUN_DIR/logger.started" 2>/dev/null || return 0
    "$LIB/logger.sh" </dev/null >/dev/null 2>>"$RUN_DIR/logger.err" &
}

# Asks the logger to rewrite the record. <> never blocks if the logger is gone.
wake_logger() {
    printf '%s\n' "$1" 1<>"$LOG_FIFO"
}
