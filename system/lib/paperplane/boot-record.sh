# Sourced by logger.sh (record_parts) after common.sh and the device's facts, only when a record is
# written or a test boot's sequence steps (one logger for every device; a boot that only checks the
# SD tuning cache never parses this file). The record: its reads, its text and csv, its rotation on GAMES, or its
# counter and rotation on BOOT when it falls back there (logger.sh write_record). POSIX sh plus `local`; reads only,
# after the first frame, but for the record's own files on GAMES, BOOT and tmpfs.
#
# Device parts come from the facts (common.sh device_facts): the loader (PP_LOADER_KIND, PP_LOADER_READ),
# the sequence (PP_CAP_SEQUENCE, PP_SEQ_DIR), the record's device files (PP_RECORD_*). A test boot's
# record has every part; PP_RECORD_ALWAYS names the shared parts a device's record has without the
# test word too (record_has).

. "$LIB/startup-record.sh"; . "$LIB/sleep-record.sh"

PSTORE_MAX_BYTES=262144
RECORD_TXT=$RUN_DIR/record.txt
RECORD_CSV=$RUN_DIR/record.csv
BOOT_NO_FILE=$RUN_DIR/boot_no
# Rotation (rotate_logs): GAMES's PaperPlane/logs keeps the newest GAMES_KEEP boots' system records (a few hundred KiB
# each), a test boot's ROTATE_KEEP; BOOT's logs/, where a record goes only when GAMES cannot be written, the newest
# ROTATE_KEEP boots' records by number.
ROTATE_KEEP=100
GAMES_KEEP=20
# An image with the soak test (soaktest, a test kit's) keeps a whole run's records: 250 cycles and the boots around it.
[ -x "$LIB/soaktest" ] && ROTATE_KEEP=300
testlog_on && GAMES_KEEP=$ROTATE_KEEP
ROTATE_MAX_BOOTS=50
# Which U-Boot the card's slot holds.
# The header of the first of its four copies, read once per boot after the first frame, on a
# device whose loader is named that way (PP_LOADER_KIND rk_slot_crc, PP_LOADER_SLOT_SECTOR).
UBOOT_SLOT_SECTOR=${PP_LOADER_SLOT_SECTOR:-}
UBOOT_SLOT=$RUN_DIR/uboot_slot
# Which loader the card holds, by its hash (PP_LOADER_KIND sha256, the RG SP): the image builder
# writes LOADER_CONF, the loader's first sector (16 on the RG SP, where the boot ROM looks), its length
# in sectors and their SHA-256. Read once per boot after the first frame.
LOADER_CONF=${PAPERPLANE_LOADER_CONF:-$PAPERPLANE_ROOT/etc/paperplane-loader}
LOADER_STATUS=$RUN_DIR/loader
# Test images with a boot sequence (PP_CAP_SEQUENCE): the boot sequence on BOOT (sequence.sh). The entry that ran is
# pp_entry= on the kernel command line (the image builder adds it to every entry).
SEQUENCE_STATUS=$RUN_DIR/sequence
SEQUENCE_DONE=$RUN_DIR/sequence.done
# The loader's boot stages, which a U-Boot built with BOOTSTAGE_FDT puts in the kernel's device tree
# (the H700 loaders). Read once per boot by read_bootstage, never before the first frame.
BOOTSTAGE_DIR=${PAPERPLANE_BOOTSTAGE_DIR:-$PROC/device-tree/bootstage}
BOOTSTAGE_STATUS=$RUN_DIR/bootstage
BOOTSTAGE_RECORDS=$RUN_DIR/bootstage.txt

# full_record: the record with every part: a test boot's, or one with Diagnostic logs on (logger.sh DIAG_FILE). A
# failure's alone has the shared parts. No fork.
full_record() {
    testlog_on || [ -e "$DIAG_FILE" ]
}

# record_has PART: a shared part of the record that a device may have only on a test boot. In a full
# record every one; otherwise those named in the device's PP_RECORD_ALWAYS: stages (the loader's boot
# stages lines), entry (the pp_entry= and sequence= lines), backlight (the backlight's now: lines).
# No fork.
record_has() {
    full_record && return 0
    case " ${PP_RECORD_ALWAYS:-} " in *" $1 "*) return 0 ;; esac
    return 1
}

section() {
    local title rc
    title=$1
    shift
    printf '\n== %s ==\n' "$title"
    "$@"
    rc=$?
    [ "$rc" -eq 0 ] || printf '[%s failed, rc=%s]\n' "$1" "$rc"
}

show_marker() {
    read_first_line "$RUN_DIR/$2"
    printf '%s=%s\n' "$1" "$LINE"
}

# The "power supply" section by the device's fixed files (PP_RECORD_SUPPLIES, "<entry>/<file>" words);
# a device without them lists every entry by type (power_supply_lines, startup-record.sh).
power_supply_values() {
    local f
    for f in ${PP_RECORD_SUPPLIES:-}; do
        read_first_line "$SYS/class/power_supply/$f"
        printf '%s=%s\n' "$f" "$LINE"
    done
}

# pstore holds console and oops text from the previous boot, if RAM survived.
pstore_files() {
    local d f
    d=$SYS/fs/pstore
    [ -d "$d" ] || { printf 'no pstore directory\n'; return 0; }
    is_mounted /sys/fs/pstore || mount -t pstore pstore "$d" 2>/dev/null
    for f in "$d"/*; do
        [ -f "$f" ] || continue
        printf '%s %s\n' '---' "${f##*/}"
        head -c "$PSTORE_MAX_BYTES" "$f"
        printf '\n'
    done
    return 0
}

# Then the device's devfreq entries (PP_RECORD_DEVFREQ), governor and cur_freq each.
cpu_gpu_values() {
    local f d
    for f in devices/system/cpu/cpufreq/policy0/scaling_governor \
        devices/system/cpu/cpufreq/policy0/cpuinfo_max_freq \
        devices/system/cpu/cpufreq/policy0/scaling_cur_freq \
        devices/system/cpu/cpufreq/policy0/scaling_max_freq; do
        read_first_line "$SYS/$f"
        printf '%s=%s\n' "$f" "$LINE"
    done
    for d in ${PP_RECORD_DEVFREQ:-}; do
        for f in "class/devfreq/$d/governor" "class/devfreq/$d/cur_freq"; do
            read_first_line "$SYS/$f"
            printf '%s=%s\n' "$f" "$LINE"
        done
    done
}

# What reading a crash needs: whether addresses are random this boot, and how the
# kernel answers a large mapping. cat, not read_first_line: a sysctl file answers only a read at offset 0, and the
# shell's read takes one byte at a time.
address_space_values() {
    local f
    for f in kernel/randomize_va_space vm/overcommit_memory; do
        printf '%s=%s\n' "$f" "$(cat "$PROC/sys/$f" 2>/dev/null)"
    done
}

# The load and memory at the record: /proc/loadavg, the CPU's time counters (/proc/stat's cpu line), /proc/meminfo's
# total, free, available, cached, shared and CMA lines, and each process with over 1 MiB resident (its name, pid and
# resident KiB from /proc/<pid>/comm and statm: 4 KiB pages on both chips). Reads only, no fork.
cpu_memory() {
    local k v u p comm size rss
    read_first_line "$PROC/loadavg"; printf 'loadavg=%s\n' "$LINE"
    read_first_line "$PROC/stat"; printf 'stat=%s\n' "$LINE"
    if [ -r "$PROC/meminfo" ]; then
        while read -r k v u; do
            case $k in
                MemTotal:|MemFree:|MemAvailable:|Cached:|Shmem:|CmaTotal:|CmaFree:) printf '%s %s %s\n' "$k" "$v" "$u" ;;
            esac
        done <"$PROC/meminfo"
    fi
    for p in "$PROC"/[0-9]*; do
        read -r size rss _ 2>/dev/null <"$p/statm" || continue
        is_uint "$rss" && [ "$rss" -ge 256 ] || continue
        read_first_line "$p/comm"
        printf 'rss_kib=%s pid=%s %s\n' "$(( rss * 4 ))" "${p##*/}" "$LINE"
    done
    return 0
}

# The menu's settings at the record (GAMES's PaperPlane/settings.txt: no name, address or account is in it), from
# GAMES where the record found it (logger.sh GAMES_DIR), else where it is mounted.
settings_file() {
    local d
    for d in "${GAMES_DIR:-}" "$GAMES_MNT"; do
        [ -n "$d" ] && [ -r "$d/PaperPlane/settings.txt" ] || continue
        head -c 4096 "$d/PaperPlane/settings.txt"
        return 0
    done
    printf '(GAMES not mounted, or no settings yet)\n'
}

# The value the volume control holds, after the frontend's wrapper. Not on the first
# frame path: the logger runs later. The diagnostic route has the same files. The device's
# card and control (PP_RECORD_MIXER "<card> <control>") and amixer's library folders under the
# root (PP_RECORD_LIBPATH); nothing without them.
mixer_values() {
    local m rest lib libpath
    m=${PP_RECORD_MIXER:-}
    [ -n "$m" ] || return 0
    [ -x "$PAPERPLANE_ROOT/usr/bin/amixer" ] || return 0
    rest=${PP_RECORD_LIBPATH:-}
    libpath=
    while [ -n "$rest" ]; do
        lib=${rest%%:*}
        if [ "$lib" = "$rest" ]; then rest=; else rest=${rest#*:}; fi
        libpath=${libpath:+$libpath:}$PAPERPLANE_ROOT$lib
    done
    LD_LIBRARY_PATH=$libpath "$PAPERPLANE_ROOT/usr/bin/amixer" -c "${m%% *}" sget "${m#* }"
}

# Only in images with Wi-Fi. Reads ppwifi's files; never waits for the radio.
wifi_status() {
    [ -r "$WIFI_DEVICE_CONF" ] || { printf 'no Wi-Fi in this image\n'; return 0; }
    "$LIB/ppwifi" status
}

# wifi_file FILE [BYTES]: a Wi-Fi file, or its last BYTES; one line instead when it is absent
# or empty (Wi-Fi not used this boot, or no power-off yet), so that is not a read error.
wifi_file() {
    if [ ! -e "$1" ]; then
        printf '(absent: %s)\n' "$WIFI_ABSENT"
    elif [ ! -s "$1" ]; then
        printf '(empty)\n'
    elif [ -n "${2:-}" ]; then
        tail -c "$2" "$1"
    else
        cat "$1"
    fi
}

wifi_log() { WIFI_ABSENT='Wi-Fi was not used this boot'; wifi_file "$RUN_DIR/wifi.log" 65536; }
wifi_errors() { WIFI_ABSENT='Wi-Fi was not used this boot'; wifi_file "$RUN_DIR/ppwifi.err" 8192; }
wifi_stop() { WIFI_ABSENT='written at power-off, in images with Wi-Fi'; wifi_file "$RUN_DIR/wifi_stop"; }
# Images with Bluetooth only: shutdown.sh's bt_stop (ppbt shutdown's rc) and bt.log's lines of that stop.
bt_stop() {
    WIFI_ABSENT='written at power-off when Bluetooth ran this boot'
    wifi_file "$RUN_DIR/bt_stop"
    [ -e "$RUN_DIR/bt_stop" ] || return 0
    grep 'src=shutdown' "$RUN_DIR/bt.log" 2>/dev/null || printf '(no shutdown line in bt.log)\n'
}
# A full record with Bluetooth: ppbt's own lines of bt.log, the last 200 (its on, off, sleep, wake and power-off, with
# the why of a STUCK, and its audio steps), by their first word. No line of ppbt's holds a name or an address
# (test_ppbt); the agent's lines, which can name a device, are bt_agent_lines'. The record is masked as a whole
# (mask_net).
bt_lines() {
    [ -e "$RUN_DIR/bt.log" ] || { printf '(absent: Bluetooth was not used this boot)\n'; return 0; }
    grep -E '^[0-9]+ (on|off|suspend|resume|host_bind|host_unbind|radio|restore|save|choice|lock|job|audio) ' "$RUN_DIR/bt.log" \
        | tail -n 200
}
# The agent's lines of bt.log (ppbt-agent's: every line that is not ppbt's own, bt_lines), the last 200, with no
# device's name: name="..." (the agent writes a name without a double quote) and name_hex= become set; addresses are
# masked with the record (mask_net).
BT_RUN=${PPBT_RUN:-$PAPERPLANE_ROOT/run/ppbt}
BT_AUDIO_RUN=${PPBT_AUDIO_RUN:-$PAPERPLANE_ROOT/run/ppbt-audio}
bt_agent_lines() {
    [ -e "$RUN_DIR/bt.log" ] || { printf '(absent: Bluetooth was not used this boot)\n'; return 0; }
    grep -v -E '^[0-9]+ (on|off|suspend|resume|host_bind|host_unbind|radio|restore|save|choice|lock|job|audio) ' \
        "$RUN_DIR/bt.log" | tail -n 200 | bt_names
    return 0
}
# bt_names: name="..." and name_hex= values set (a device's name), the rest as it is.
bt_names() {
    "$BUSYBOX" sed -E -e 's/(^|[^A-Za-z0-9_])name="[^"]*"/\1name=set/g' \
        -e 's/(^|[^A-Za-z0-9_])name_hex=[^[:space:]]*/\1name_hex=set/g'
}
# ppbt's errors (ppbt.err: its scripts' and programs' error output), the last 8 KiB, without a device's name.
bt_errors() { tail -c 8192 "$RUN_DIR/ppbt.err" | bt_names; }
# bt_daemon_log FILE BYTES: the last BYTES of a Bluetooth daemon's own output on tmpfs (bluetoothd, D-Bus, BlueALSA:
# run/ppbt), without its lines that can name a device (a name, an alias, a signal strength); addresses are masked with
# the record (mask_net).
bt_daemon_log() {
    [ -e "$BT_RUN/$1" ] || { printf '(absent: not started this boot)\n'; return 0; }
    tail -c "$2" "$BT_RUN/$1" | grep -v -i -E 'name|alias|rssi'
    return 0
}
time_log() { WIFI_ABSENT='no time sync this boot'; wifi_file "$RUN_DIR/time.log" 16384; }
time_errors() { WIFI_ABSENT='no time sync this boot'; wifi_file "$RUN_DIR/pptime.err" 4096; }
time_status() { [ -x "$LIB/pptime" ] && "$LIB/pptime" status; }
xfer_log() { WIFI_ABSENT='no file transfer this boot'; wifi_file "$RUN_DIR/xfer.log" 32768; }
xfer_errors() { WIFI_ABSENT='no file transfer this boot'; wifi_file "$RUN_DIR/ppxfer.err" 4096; }
xfer_status() { [ -x "$LIB/ppxfer" ] && "$LIB/ppxfer" status; }
# The network services (ppts: Tailscale; ppsync: Syncthing; images with Wi-Fi): their status, their own lines and,
# on a test boot, the probe's (netapps.log) and Syncthing's warnings and errors. PaperPlane's lines hold no address,
# key or link; Syncthing's are masked with the record (mask_net).
net_status() {
    [ -x "$LIB/ppnet" ] || return 0
    "$LIB/ppnet" status
    printf 'tailscale:'; "$LIB/ppts" status | "$BUSYBOX" sed 's/^address=..*/address=set/' | while IFS= read -r l; do printf ' %s' "$l"; done
    printf '\nsyncthing:'; "$LIB/ppsync" status | while IFS= read -r l; do printf ' %s' "$l"; done
    printf '\n'
}
net_log() { WIFI_ABSENT='not used this boot'; wifi_file "$RUN_DIR/$1" 16384; }
# Tailscale's own output (run/ppts/tailscaled.log: kept on tmpfs when a record is due, ppts): its last 40 lines that
# report a problem, through mask_ts; addresses with the record (mask_net). Past 1 MiB the file keeps its last 256 KiB
# (tailscaled appends, so it writes on at the new end).
TS_LOG=${PPTS_RUN:-$PAPERPLANE_ROOT/run/ppts}/tailscaled.log
ts_problems() {
    local size
    [ -e "$TS_LOG" ] || { printf '(absent: Tailscale did not run with its log this boot)\n'; return 0; }
    set -- $(wc -c <"$TS_LOG")
    size=${1:-}
    if is_uint "$size" && [ "$size" -gt 1048576 ]; then
        tail -c 262144 "$TS_LOG" >"$TS_LOG.tmp" &&
            cat "$TS_LOG.tmp" >"$TS_LOG"
        rm -f "$TS_LOG.tmp"
    fi
    grep -i -E 'error|fail|warn|health|unable|cannot|denied|timeout|timed out|refused|panic' "$TS_LOG" | tail -n 40 |
        mask_ts
    return 0
}
# mask_ts: Tailscale's lines without what names the person, their tailnet or its machines: an e-mail address or any
# other word with an @ (a login name) <user>; a node, machine, disco or network-lock key (nodekey:, machinekey:,
# discokey:, nlpub:, privkey:, with its hex) key:set, and a short one in brackets ([AbCdE], as Tailscale shows a node)
# [node], or after d: (a disco key's) d:set; a tailnet's DNS name (*.ts.net, *.beta.tailscale.net) <tailnet>; a link
# <url>. Addresses are left to mask_net, which runs over the whole record.
mask_ts() {
    "$BUSYBOX" sed -E \
        -e 's#https?://[^[:space:]"]+#<url>#g' \
        -e 's/[^[:space:]"<>(),=:]+@[^[:space:]"<>(),]+/<user>/g' \
        -e 's/(nodekey|machinekey|discokey|nlpub|privkey|nlpriv):[0-9A-Fa-f]+/\1:set/g' \
        -e 's/\[[A-Za-z0-9+\/]{5}\]/[node]/g' \
        -e 's/(^|[^A-Za-z0-9])d:[0-9a-f]{16}/\1d:set/g' \
        -e 's/[A-Za-z0-9.-]+\.(ts\.net|beta\.tailscale\.net)/<tailnet>/g'
}
sync_warnings() {
    cat "$PAPERPLANE_ROOT/run/ppsync/syncthing.log.0" "$PAPERPLANE_ROOT/run/ppsync/syncthing.log" 2>/dev/null |
        grep -E ' (WRN|ERR) ' | tail -n 40 | mask_sync
}
# mask_sync: Syncthing's lines without what names the person's devices, folders and files; the time, the level, the
# message, the error text and the other attributes stay. A device ID (eight groups of seven base32 characters) and a
# short one (seven, after "device", "device=" or "device.id=", quoted or not) become <device>; the value of a folder,
# folder.id or any key ending in label, path, name, dir or file (Syncthing quotes a value that holds a space, a quote
# or a parenthesis) becomes set, an empty one stays; a quoted folder after "folder" (an older message's form, with
# its "(id)") <folder>; an absolute path left (in an error's text) <path>, up to a quote or a colon, which no name on
# a FAT or exFAT card holds. Addresses are left to mask_net, which runs over the whole record.
mask_sync() {
    "$BUSYBOX" sed -E \
        -e 's/[A-Z2-7]{7}(-[A-Z2-7]{7}){7}/<device>/g' \
        -e 's/([Dd]evice(\.id)?[= ]"?)[A-Z2-7]{7}([^A-Za-z0-9]|$)/\1<device>\3/g' \
        -e 's/([a-z.]*(label|path|name|dir|file)|folder(\.id)?)=("([^"\\]|\\.)*"|[^ )"][^ )]*)/\1=set/g' \
        -e 's/([Ff]older )"([^"\\]|\\.)*"( \([^ )]*\))?/\1<folder>/g' \
        -e 's#(^|[ "=(])/[^":]*#\1<path>#g'
}

csv_clean_file() {
    [ -r "$1" ] && tr -d '\000,"\r\n' <"$1"
}

# charger_state: sets USB_STATE, the csv's usb_state: each charger supply's online value, as
# usb=<online> for type USB and ac=<online> for type Mains (its own name for another type), ';'
# between, empty if none. The supplies are those of the device's fixed "<entry>/online" files
# (PP_RECORD_SUPPLIES: rk817-charger, type USB, on the A10 Mini V4 and the R36S on Linux 7.2) or,
# without fixed files, every entry of /sys/class/power_supply but the Battery (the RG SP:
# axp20x-usb, type USB). No name is assumed here.
charger_add() {
    local key
    [ -e "$1/online" ] || return 0
    read_first_line "$1/type"
    case $LINE in
        Battery) return 0 ;;
        USB) key=usb ;;
        Mains) key=ac ;;
        *) key=${1##*/} ;;
    esac
    read_first_line "$1/online"
    USB_STATE="${USB_STATE:+$USB_STATE;}$key=$LINE"
}

charger_state() {
    local f
    USB_STATE=
    if [ -n "${PP_RECORD_SUPPLIES:-}" ]; then
        for f in $PP_RECORD_SUPPLIES; do
            case $f in */online) charger_add "$SYS/class/power_supply/${f%/online}" ;; esac
        done
        return 0
    fi
    for f in "$SYS"/class/power_supply/*; do
        [ -d "$f" ] && charger_add "$f"
    done
    return 0
}

# Unknown markers stay empty and are never estimated. T4 and T5 need the video. The notes name the
# card's entry and sequence and the loader's stamps where the record has those parts (record_has).
compose_csv() {
    local why t2 t3 draw first battery usb_state model notes frontend gs ge modules entry seq stages
    why=$1
    read_first_line "$RUN_DIR/t2"; t2=$LINE
    read_first_line "$RUN_DIR/t3"; t3=$LINE
    read_first_line "$RUN_DIR/menu_first_draw"; draw=$LINE
    read_first_line "$RUN_DIR/first_input"; first=$LINE
    read_first_line "$RUN_DIR/frontend"; frontend=$LINE
    read_first_line "$RUN_DIR/t_games_start"; gs=$LINE
    read_first_line "$RUN_DIR/t_games_end"; ge=$LINE
    read_first_line "$RUN_DIR/modules"; modules=${LINE%% /*}
    read_first_line "$SYS/class/power_supply/battery/capacity"; battery=$LINE
    charger_state; usb_state=$USB_STATE
    model=$(csv_clean_file "$PAPERPLANE_ROOT/proc/device-tree/model")
    notes="record=$why"
    if record_has entry; then
        read_first_line "$RUN_DIR/pp_entry"; entry=$LINE
        seq=$(csv_clean_file "$SEQUENCE_STATUS")
        notes="$notes;pp_entry=${entry:-none};sequence=${seq:-not read}"
    fi
    if record_has stages; then
        read_first_line "$BOOTSTAGE_STATUS"; stages=${LINE%% (*}; stages=${stages#bootstage=}
        notes="$notes;loader_stamps=${stages:-not read}"
    fi
    notes="$notes;t1=0 is the kernel uptime zero not a measurement;times are /proc/uptime seconds"
    printf 'run_id,build_id,device_revision,card_id,boot_type,usb_state,battery_percent,t0_reference,t1_kernel,t2_init,t3_handoff,t4_first_frame,t5_responsive,clock_basis,boot_success,notes,menu_first_draw,first_input,frontend,t_games_start,t_games_end,first_module_start_end_rc\n'
    printf '%s,%s,%s,,,%s,%s,,0,%s,%s,,,proc_uptime_s,,%s,%s,%s,%s,%s,%s,%s\n' \
        "$BOOT_NO" "$BUILD_ID" "$model" "$usb_state" "$battery" \
        "$t2" "$t3" "$notes" "$draw" "$first" "$frontend" "$gs" "$ge" "$modules"
}

# One 512-byte read of the card at the U-Boot slot, once per boot: the Rockchip loader
# header's payload CRC (offset 0x18, little-endian) names the build. Read only.
read_uboot_slot() {
    local disk t0
    [ -e "$UBOOT_SLOT" ] && return 0
    if [ "${PP_LOADER_KIND:-}" != rk_slot_crc ] || ! is_uint "$UBOOT_SLOT_SECTOR"; then
        printf 'u_boot_slot=none on this device\n' >"$UBOOT_SLOT"
        return 0
    fi
    uptime_now; t0=$UPTIME_NOW
    disk=${BOOT_DEV%p[0-9]}
    set -- $(dd if="$disk" bs=512 skip="$UBOOT_SLOT_SECTOR" count=1 2>/dev/null | od -An -tx1 -v -N 32)
    if [ "$#" -eq 32 ] && [ "$1$2$3$4$5$6$7$8" = 4c4f414445522020 ]; then
        printf 'u_boot_slot=crc32:%s%s%s%s\n' "${28}" "${27}" "${26}" "${25}" >"$UBOOT_SLOT"
    else
        printf 'u_boot_slot=unreadable (%s bytes)\n' "$#" >"$UBOOT_SLOT"
    fi
    # When the raw read ran, and for which record: at a quick reboot it is the shutdown's.
    uptime_now
    printf 'u_boot_slot_read=%s..%s record=%s\n' "$t0" "$UPTIME_NOW" "${RECORD_WHY:-?}" >"$UBOOT_SLOT.time"
}

# The loader's sectors read from the card and hashed, once per boot, and compared with what the
# image was built with (LOADER_CONF). Read only.
read_loader() {
    local disk t0 key value first count want found
    [ -e "$LOADER_STATUS" ] && return 0
    uptime_now; t0=$UPTIME_NOW
    first= count= want=
    if [ -r "$LOADER_CONF" ]; then
        while IFS='=' read -r key value; do
            case $key in
                LOADER_FIRST_SECTOR) first=$value ;;
                LOADER_SECTORS) count=$value ;;
                LOADER_SHA256) want=$value ;;
            esac
        done <"$LOADER_CONF"
    fi
    if ! is_uint "$first" || ! is_uint "$count"; then
        printf 'loader=unknown (no %s)\n' "$LOADER_CONF" >"$LOADER_STATUS"
        return 0
    fi
    disk=${BOOT_DEV%p[0-9]}
    set -- $(dd if="$disk" bs=512 skip="$first" count="$count" 2>/dev/null | "$BUSYBOX" sha256sum)
    found=${1:-}
    if [ "${#found}" -ne 64 ]; then
        printf 'loader=unreadable sectors=%s+%s\n' "$first" "$count" >"$LOADER_STATUS"
    elif [ "$found" = "$want" ]; then
        printf 'loader=sha256:%s sectors=%s+%s match=yes\n' "$found" "$first" "$count" >"$LOADER_STATUS"
    else
        printf 'loader=sha256:%s sectors=%s+%s match=no expected=%s\n' "$found" "$first" "$count" "$want" >"$LOADER_STATUS"
    fi
    # When the raw read ran, and for which record: at a quick reboot it is the shutdown's.
    uptime_now
    printf 'loader_read=%s..%s record=%s\n' "$t0" "$UPTIME_NOW" "${RECORD_WHY:-?}" >"$LOADER_STATUS.time"
}

# The loader's identity by its kind (PP_LOADER_KIND): rk_slot_crc, the U-Boot slot's header CRC;
# sha256, the hash of its sectors. No kind: nothing is read.
read_loader_kind() {
    case ${PP_LOADER_KIND:-} in
        rk_slot_crc) read_uboot_slot ;;
        sha256) read_loader ;;
    esac
    return 0
}

# The loader's boot stages: one child of /proc/device-tree/bootstage per U-Boot record, named 0, 1,
# ... (newest first, numbers may skip), each with name (a string) and mark (a point in time) or
# accum (a duration), 4 bytes big-endian, microseconds of the 24 MHz counter the kernel's pp_boot
# line also reads (U-Boot v2026.01 common/bootstage.c:269-313). One line per record, in the node's
# order; a host reader sorts and splits them. No node: the loader has no stamps
# (ROCKNIX's, PaperPlane's built without them, or another device's loader), not an error, and nothing is run.
# Two processes per record (tr, od), so this runs once per boot and only when nothing can be
# waiting for a first frame: the menu has drawn (menu_first_draw), the boot gave up (fatal), or it
# is powering off or rebooting. Otherwise the record says "not read yet" and a later one reads it.
read_bootstage() {
    local d kind n t0
    [ -e "$BOOTSTAGE_STATUS" ] && return 0
    case $RECORD_WHY in
        shutdown-*) ;;
        *) [ -e "$RUN_DIR/menu_first_draw" ] || [ -e "$RUN_DIR/fatal" ] || return 0 ;;
    esac
    uptime_now; t0=$UPTIME_NOW
    printf 'bootstage_read=%s record=%s\n' "$t0" "${RECORD_WHY:-?}" >"$BOOTSTAGE_STATUS.time"
    if [ ! -d "$BOOTSTAGE_DIR" ]; then
        printf 'bootstage=absent (no /proc/device-tree/bootstage: a loader without stamps)\n' >"$BOOTSTAGE_STATUS"
        return 0
    fi
    n=0
    for d in "$BOOTSTAGE_DIR"/*; do
        [ -d "$d" ] || continue
        kind=mark
        [ -f "$d/mark" ] || kind=accum
        set -- $(od -A n -v -t u1 "$d/$kind" 2>/dev/null)
        if [ "$#" -eq 4 ] && is_uint "$1$2$3$4"; then
            set -- "$(( ($1 << 24) | ($2 << 16) | ($3 << 8) | $4 ))"
        else
            set -- "bad($# bytes)"
        fi
        printf 'bootstage node=%s %s_us=%s name=%s\n' "${d##*/}" "$kind" "$1" \
            "$(tr -d '\000\r\n' <"$d/name" 2>/dev/null)"
        n=$(( n + 1 ))
    done >"$BOOTSTAGE_RECORDS"
    uptime_now
    printf 'bootstage=%s records\n' "$n" >"$BOOTSTAGE_STATUS"
    printf 'bootstage_read=%s..%s record=%s\n' "$t0" "$UPTIME_NOW" "${RECORD_WHY:-?}" >"$BOOTSTAGE_STATUS.time"
}

# The reads made only for the record, before BOOT is mounted, each once per boot. In a full record the
# start-up clock line (clock_mark), and the loader's boot stages after the loader. The loader by the
# device's rule (PP_LOADER_READ): every_record, at every record (the V4's U-Boot slot);
# test_first_record_or_failure_poweroff, in a full record from its first record, and otherwise
# only for a power-off or restart record, with the boot stages (the RG SP's: about 140 ms).
record_reads() {
    full_record && clock_mark
    case ${PP_LOADER_READ:-} in
        every_record) read_loader_kind ;;
        test_first_record_or_failure_poweroff)
            if full_record; then
                read_loader_kind
            else
                case $RECORD_WHY in shutdown-*) read_loader_kind; read_bootstage ;; esac
            fi ;;
    esac
    full_record && read_bootstage
    return 0
}

# entry_record: the card's entry (pp_entry= on the kernel command line, "none" without), for every record that has
# the entry part (ENTRY, empty without); without a sequence (PP_CAP_SEQUENCE) its line too: "none on this device".
# No mount.
entry_record() {
    local word
    ENTRY=
    read_first_line "$PROC/cmdline"
    for word in $LINE; do
        case $word in pp_entry=*) ENTRY=${word#pp_entry=} ;; esac
    done
    printf '%s\n' "${ENTRY:-none}" >"$RUN_DIR/pp_entry"
    [ "${PP_CAP_SEQUENCE:-0}" = 1 ] || printf 'none on this device\n' >"$SEQUENCE_STATUS"
}

# sequence_record: on a device with a sequence (PP_CAP_SEQUENCE) the boot sequence (sequence.sh, in BOOT's
# PP_SEQ_DIR): at the power-off or reboot, once per boot, it counts this boot and may move the card to its next entry;
# otherwise it only reads where the card is. Its line goes in the record. BOOT is mounted (logger.sh boot_write).
sequence_record() {
    local drawn setup
    entry_record
    [ -e "$SEQUENCE_DONE" ] && return 0
    [ "${PP_CAP_SEQUENCE:-0}" = 1 ] || return 0
    case $RECORD_WHY in
        shutdown-*)
            drawn=0
            [ -e "$RUN_DIR/menu_first_draw" ] && drawn=1
            setup=0
            [ -e "$RUN_DIR/games_setup" ] && setup=1
            : >"$SEQUENCE_DONE"
            "$LIB/sequence.sh" step "$BOOT_MNT/$PP_SEQ_DIR" "$ENTRY" "$drawn" "$setup" \
                >"$SEQUENCE_STATUS" 2>>"$RUN_DIR/sequence.err" </dev/null
            ;;
        *)
            "$LIB/sequence.sh" show "$BOOT_MNT/$PP_SEQ_DIR" "$ENTRY" \
                >"$SEQUENCE_STATUS" 2>>"$RUN_DIR/sequence.err" </dev/null
            ;;
    esac
}

# The test boot's collectors. Reads only. debugfs is mounted for the clock
# tree and the SD hosts if the kernel has it and nothing mounted it; a kernel without debugfs has no
# /sys/kernel/debug (Linux fs/debugfs/inode.c debugfs_init), so nothing is run there.
debugfs_dir() {
    DEBUGFS=$SYS/kernel/debug
    [ -d "$DEBUGFS" ] || return 1
    is_mounted /sys/kernel/debug || mount -t debugfs debugfs "$DEBUGFS" 2>/dev/null
    is_mounted /sys/kernel/debug
}

# The display, video PLL and SD lines of the clock tree, with its header.
clock_lines() {
    debugfs_dir || { printf 'no debugfs\n'; return 0; }
    [ -r "$DEBUGFS/clk/clk_summary" ] || { printf 'no clk_summary\n'; return 0; }
    grep -E 'enable|-----|pll-video|tcon|lcd|mmc|pll-de|de |mixer|hdmi' "$DEBUGFS/clk/clk_summary"
}

mmc_ios() {
    local d
    debugfs_dir || { printf 'no debugfs\n'; return 0; }
    for d in "$DEBUGFS"/mmc*; do
        [ -r "$d/ios" ] || continue
        printf -- '-- %s\n' "${d##*/}"
        cat "$d/ios"
    done
    return 0
}

power_supply_uevents() {
    local d
    for d in "$SYS"/class/power_supply/*; do
        [ -r "$d/uevent" ] || continue
        printf -- '-- %s\n' "${d##*/}"
        cat "$d/uevent"
    done
    return 0
}

# Sound: the card's files. Control names need amixer or an ioctl reader, and the record has neither.
sound_card() {
    [ -d "$PROC/asound/card0" ] || { printf 'no card0\n'; return 0; }
    ls -l "$PROC/asound/card0"
    cat "$PROC/asound/card0/id" 2>/dev/null
}

# The device's regulators (PP_RECORD_REGULATORS; the RG SP: vdd-dram) as the regulator framework has
# them, and the kernel's lines about them and its pp_boot lines.
dram_and_stamps() {
    local r n pattern
    for r in "$SYS"/class/regulator/regulator.*; do
        [ -n "${PP_RECORD_REGULATORS:-}" ] || break
        [ -r "$r/name" ] || continue
        read_first_line "$r/name"
        case " $PP_RECORD_REGULATORS " in *" $LINE "*) ;; *) continue ;; esac
        printf '%s name=%s' "${r##*/}" "$LINE"
        read_first_line "$r/microvolts"; printf ' microvolts=%s' "$LINE"
        read_first_line "$r/state"; printf ' state=%s\n' "$LINE"
    done
    pattern=
    for n in ${PP_RECORD_REGULATORS:-}; do pattern="$pattern$n|"; done
    dmesg 2>/dev/null | grep -E "${pattern}pp_boot"
    return 0
}

# fat_dirty=: the boot card's partitions whose FAT the kernel found dirty when this boot mounted
# them (fs/fat/inode.c fat_set_state: "FAT-fs (<dev>): Volume was not properly unmounted"), or
# none. A dirty one means an earlier boot ended without a clean unmount.
fat_dirty_line() {
    local disk line dev list
    disk=${BOOT_DEV##*/}
    disk=${disk%p[0-9]}
    list=
    dmesg 2>/dev/null | grep -F 'Volume was not properly unmounted' >"$RUN_DIR/fat_dirty.tmp" 2>/dev/null
    while IFS= read -r line; do
        dev=${line#*FAT-fs (}
        dev=${dev%%)*}
        case $dev in "$disk"p[0-9]*) ;; *) continue ;; esac
        case ",$list," in *",$dev,"*) ;; *) list=$list,$dev ;; esac
    done <"$RUN_DIR/fat_dirty.tmp"
    rm -f "$RUN_DIR/fat_dirty.tmp"
    list=${list#,}
    printf 'fat_dirty=%s\n' "${list:-none}"
}

# record_why=: why this record is written: testlog (a test boot) or diagnostic-logs (the setting on), failure (what
# failed this boot, each once, from common.sh FAILURE_FILE), or both. No fork.
record_why_line() {
    local why list w
    why=
    if testlog_on; then why=testlog
    elif [ -e "$DIAG_FILE" ]; then why=diagnostic-logs; fi
    if [ -e "$FAILURE_FILE" ]; then
        list=
        while IFS= read -r w; do
            [ -n "$w" ] || continue
            case ",$list," in *",$w,"*) ;; *) list=$list,$w ;; esac
        done <"$FAILURE_FILE"
        list=${list#,}
        why="${why:+$why, }failure (${list:-?})"
    fi
    printf 'record_why=%s\n' "${why:-none}"
}

# record_target=: where this record is written: games (GAMES's PaperPlane/logs), or boot with why GAMES could not be
# written (logger.sh RECORD_FALLBACK) and the boot's log number (logger.sh log_no_read; none if not taken yet). No fork.
record_target_line() {
    if [ -n "${RECORD_FALLBACK:-}" ]; then
        log_no_read
        printf 'record_target=boot (%s) log_no=%s\n' "$RECORD_FALLBACK" "${LOG_NO:-none}"
    else
        printf 'record_target=games\n'
    fi
}

# The loader's line and when it was read, in the spelling of its kind (PP_LOADER_KIND).
loader_lines() {
    local f d
    case ${PP_LOADER_KIND:-} in
        rk_slot_crc) f=$UBOOT_SLOT d=u_boot_slot ;;
        sha256) f=$LOADER_STATUS d=loader ;;
        *) printf 'loader=none on this device\n'; return 0 ;;
    esac
    read_first_line "$f"
    printf '%s\n' "${LINE:-$d=not read}"
    read_first_line "$f.time"
    [ -n "$LINE" ] && printf '%s\n' "$LINE"
    return 0
}

compose_txt() {
    local why f bootctl
    why=$1
    printf 'PaperPlane boot record\n'
    printf 'boot_counter=%s\nbuild_id=%s\nrecord=%s\n' "$BOOT_NO" "$BUILD_ID" "$why"
    loader_lines
    if record_has stages; then
        read_first_line "$BOOTSTAGE_STATUS"
        printf '%s\n' "${LINE:-bootstage=not read yet (read after the first frame)}"
        read_first_line "$BOOTSTAGE_STATUS.time"
        [ -n "$LINE" ] && printf '%s\n' "$LINE"
    fi
    record_has entry && show_marker pp_entry pp_entry
    # The test boot's switch (common.sh testlog_on), one line. A record is written on a test boot,
    # where it reads on, or after a failure (step 1b), where it can read off; record_why= says which.
    if testlog_on; then printf 'testlog=on\n'; else printf 'testlog=off\n'; fi
    record_why_line
    if record_has entry; then
        read_first_line "$SEQUENCE_STATUS"
        printf 'sequence=%s\n' "${LINE:-not read}"
    fi
    fat_dirty_line
    read_first_line "$RUN_DIR/${ROTATE_NAME:-log_rotation}"
    printf 'log_rotation=%s\n' "${LINE:-not yet}"
    record_target_line
    printf 'clock=/proc/uptime seconds; t1_kernel=0 is the uptime zero by convention\n'
    printf 't1_kernel=0\n'
    show_marker t2_init t2
    show_marker t3_handoff t3
    show_marker menu_first_draw menu_first_draw
    show_marker frontend frontend
    show_marker frontend_status frontend_status
    show_marker t_games_start t_games_start
    show_marker t_games_end t_games_end
    show_marker first_input first_input
    show_marker first_input_key first_input_key
    uptime_now
    printf 'uptime_at_record=%s\n' "$UPTIME_NOW"
    show_marker stage stage
    show_marker fatal fatal
    section 'date' date
    section 'notes' cat "$RUN_DIR/notes"
    if record_has backlight; then
        section 'backlight' backlight_lines
    else
        section 'backlight' cat "$RUN_DIR/backlight"
    fi
    full_record && section 'leds (/sys/class/leds, read only)' led_lines
    section 'sd tuning cache' cat "$SDTUNE_STATUS"
    if [ -n "${PP_RECORD_SUPPLIES:-}" ]; then
        section 'power supply' power_supply_values
    else
        section 'power supply' power_supply_lines
    fi
    # Files a part writes only when it ran (the text menu and its input daemon, boot.sh's own module loading, a
    # frontend stopped by shutdown.sh): read only when present, so a boot without them has no "can't open" lines.
    [ -e "$RUN_DIR/menu_exits" ] && section 'menu exits (uptime rc)' cat "$RUN_DIR/menu_exits"
    [ -e "$RUN_DIR/menu.err" ] && section 'menu errors' cat "$RUN_DIR/menu.err"
    [ -e "$RUN_DIR/inputd.err" ] && section 'input daemon errors' cat "$RUN_DIR/inputd.err"
    [ -e "$PANEL_SWAP_STATUS" ] && section 'panel swap file' cat "$PANEL_SWAP_STATUS"
    section 'logger errors' cat "$RUN_DIR/logger.err"
    # logger.sh write_record: each earlier record of this boot (why, where, uptime at its start, its length in ms).
    [ -e "$RUN_DIR/record_times" ] && section 'records so far this boot' cat "$RUN_DIR/record_times"
    [ -s "$RUN_DIR/sequence.err" ] && section 'sequence errors' cat "$RUN_DIR/sequence.err"
    [ -e "$RUN_DIR/modules" ] && section 'modules (uptime before, after, rc, path)' cat "$RUN_DIR/modules"
    [ -e "$RUN_DIR/modules.err" ] && section 'module errors' cat "$RUN_DIR/modules.err"
    section '/proc/modules' cat "$PROC/modules"
    # frontend_exits: written at a frontend's exit (boot.sh); games_unmount: at a power-off's GAMES unmount
    # (shutdown.sh). Read only when present, as the files above.
    [ -e "$RUN_DIR/frontend_exits" ] && section 'frontend exits (uptime rc)' cat "$RUN_DIR/frontend_exits"
    section 'frontend log, last 64 KiB' tail -c 65536 "$FRONTEND_LOG"
    [ -e "$RUN_DIR/frontend_stop" ] && section 'frontend stop at power-off' cat "$RUN_DIR/frontend_stop"
    [ -e "$RUN_DIR/games_unmount" ] && section 'game partition unmount' cat "$RUN_DIR/games_unmount"
    # Only on a boot that set GAMES up, or looked at an unfinished setup (gamessetup.sh).
    [ -e "$RUN_DIR/games_setup" ] && section 'games setup (first boot)' cat "$RUN_DIR/games_setup"
    [ -s "$RUN_DIR/games_setup.err" ] && section 'games setup errors' cat "$RUN_DIR/games_setup.err"
    # Written by shutdown.sh just before this record, at a power-off or reboot.
    [ -e "$RUN_DIR/prereboot" ] && section 'state before the power-off or reboot' cat "$RUN_DIR/prereboot"
    [ -e "$RUN_DIR/reboot_test" ] && section 'reboot test' cat "$RUN_DIR/reboot_test"
    # The boot control record: what this boot wrote to it (a trial or fallback start), and the record as it is now.
    [ -e "$RUN_DIR/bootctl" ] && section 'boot control record written' cat "$RUN_DIR/bootctl"
    [ -e "$RUN_DIR/update_done" ] && section 'update file removed' cat "$RUN_DIR/update_done"
    bootctl=$PAPERPLANE_ROOT/usr/sbin/ppbootctl
    [ -x "$bootctl" ] && section 'boot control record' "$bootctl" show
    # The soak test's own notes for this boot (soaktest, a test kit's image).
    [ -e "$RUN_DIR/soaktest.log" ] && section 'soak test' cat "$RUN_DIR/soaktest.log"
    [ -s "$RUN_DIR/soaktest.err" ] && section 'soak test errors' cat "$RUN_DIR/soaktest.err"
    section 'wifi status' wifi_status
    section 'wifi log (uptime ms, event), last 64 KiB' wifi_log
    section 'wifi errors, last 8 KiB' wifi_errors
    section 'wifi stop at power-off' wifi_stop
    if [ -r "$PAPERPLANE_ROOT/etc/ppbt/device.conf" ]; then
        section 'bluetooth stop at power-off' bt_stop
        if full_record; then
            section 'bluetooth log (on, off, sleep, wake, power-off, audio), last 200 lines' bt_lines
            section "bluetooth agent's log, last 200 lines" bt_agent_lines
            [ -s "$RUN_DIR/ppbt.err" ] && section 'bluetooth errors (ppbt.err), last 8 KiB' bt_errors
            [ -e "$RUN_DIR/bt-audio.log" ] && section 'bluetooth audio relay log, last 32 KiB' \
                tail -c 32768 "$RUN_DIR/bt-audio.log"
            section "bluetoothd's log, last 16 KiB" bt_daemon_log bluetoothd.log 16384
            section "D-Bus's log, last 8 KiB" bt_daemon_log dbus.log 8192
            section "BlueALSA's log, last 8 KiB" bt_daemon_log bluealsad.log 8192
            [ -s "$BT_AUDIO_RUN/bluealsad.maps" ] && section "BlueALSA's code (r-xp maps at its first stream)" \
                cat "$BT_AUDIO_RUN/bluealsad.maps"
        fi
    fi
    section 'time sync log (uptime ms, event), last 16 KiB' time_log
    section 'time sync errors, last 4 KiB' time_errors
    section 'time status' time_status
    section 'file transfer log (uptime ms, event or request), last 32 KiB' xfer_log
    section 'file transfer errors, last 4 KiB' xfer_errors
    section 'file transfer status' xfer_status
    if [ -x "$PAPERPLANE_ROOT/usr/sbin/syncthing" ] || [ -x "$PAPERPLANE_ROOT/usr/sbin/tailscaled" ]; then
        section 'network services status' net_status
        section 'tailscale log (uptime ms, event), last 16 KiB' net_log tailscale.log
        section 'syncthing log (uptime ms, event), last 16 KiB' net_log sync.log
        if full_record; then
            section 'network services probe (uptime ms), last 16 KiB' net_log netapps.log
            section 'syncthing warnings and errors, last 40' sync_warnings
            section "tailscale's problems, last 40" ts_problems
        fi
    fi
    section 'cpu and gpu' cpu_gpu_values
    section 'load and memory (processes over 1 MiB resident)' cpu_memory
    section 'settings (PaperPlane/settings.txt)' settings_file
    section 'kernel console levels' cat "$PROC/sys/kernel/printk"
    section 'address space' address_space_values
    section '/proc/asound/cards' cat "$PROC/asound/cards"
    section 'volume control' mixer_values
    # /dev/dri, snd and input, then the device's own nodes (PP_RECORD_NODES).
    set -- "$DEV/dri" "$DEV/snd" "$DEV/input"
    for f in ${PP_RECORD_NODES:-}; do set -- "$@" "$DEV/$f"; done
    section 'device nodes' ls -l "$@"
    section '/proc/cmdline' cat "$PROC/cmdline"
    section 'uname' uname -a
    section '/proc/mounts' cat "$PROC/mounts"
    [ -e "$RUN_DIR/input_devices" ] && section 'input devices found' cat "$RUN_DIR/input_devices"
    section '/proc/bus/input/devices' cat "$PROC/bus/input/devices"
    [ -e "$BOOTSTAGE_RECORDS" ] && section 'loader boot stages (/proc/device-tree/bootstage)' cat "$BOOTSTAGE_RECORDS"
    if full_record; then
        section "${PP_RECORD_REGULATORS:+$PP_RECORD_REGULATORS and }pp_boot" dram_and_stamps
        section 'clocks: display, video PLL, SD' clock_lines
        section 'SD hosts (debugfs ios)' mmc_ios
        section 'power supplies (uevent)' power_supply_uevents
        section 'sound card 0' sound_card; games_sections; sleep_sections
    fi
    section 'pstore from the previous boot' pstore_files
    section 'dmesg' dmesg
    full_record && section 'power state (/sys/class/power_supply, read only)' power_state
    return 0
}

# Picks the counter once per boot. The highest existing record also counts, so a
# torn boot_count.txt cannot make a later boot overwrite an earlier record.
allocate_boot_no() {
    local n f v
    if [ -r "$BOOT_NO_FILE" ]; then
        read_first_line "$BOOT_NO_FILE"
        BOOT_NO=$LINE
        BOOT_NAME=$(printf 'boot-%05d' "$BOOT_NO")
        return 0
    fi
    n=0
    read_first_line "$BOOT_MNT/logs/boot_count.txt"
    case $LINE in
        ''|*[!0-9]*|0*|??????????*) ;;
        *) n=$LINE ;;
    esac
    for f in "$BOOT_MNT"/logs/boot-*.txt; do
        [ -f "$f" ] || continue
        v=${f##*/boot-}
        v=${v%.txt}
        while [ "${v#0}" != "$v" ]; do v=${v#0}; done
        case $v in
            ''|*[!0-9]*|??????????*) continue ;;
        esac
        [ "$v" -gt "$n" ] && n=$v
    done
    BOOT_NO=$(( n + 1 ))
    printf '%s\n' "$BOOT_NO" >"$BOOT_MNT/logs/boot_count.txt" || return 1
    printf '%s\n' "$BOOT_NO" >"$BOOT_NO_FILE"
    BOOT_NAME=$(printf 'boot-%05d' "$BOOT_NO")
    return 0
}

# record_no NAME: sets REC_NO to the number of a record's name, <REC_PREFIX>-<digits>.txt or .csv (boot-, or system-
# on GAMES: write_files), the whole name (leading zeros taken off: ash reads them as octal). Returns 1 for anything
# else.
record_no() {
    local v p
    REC_NO=
    p=${REC_PREFIX:-boot}
    case $1 in "$p"-*.txt|"$p"-*.csv) ;; *) return 1 ;; esac
    v=${1#"$p"-}
    v=${v%.???}
    case $v in ''|*[!0-9]*|??????????*) return 1 ;; esac
    while [ "${v#0}" != "$v" ]; do v=${v#0}; done
    REC_NO=${v:-0}
}

# Log rotation, once per boot: GAMES's PaperPlane/logs keeps the system-N records of the newest GAMES_KEEP boots by
# number, this boot's always among them; BOOT/logs the records (boot-N.txt and .csv) of the newest ROTATE_KEEP
# (write_files sets REC_DIR, REC_PREFIX, REC_KEEP and ROTATE_NAME). Only at the settled write: t_settled
# is there (10 s into boot.sh's timer, after the first frame), and never once a power-off or
# reboot is under way. At most ROTATE_MAX_BOOTS boots' records go in one boot, so a card with
# many more is cleaned over a few boots and BOOT stays mounted only briefly. Nothing else in logs/
# is touched: boot_count.txt, a .tmp or .ctmp left by a torn write, any other file. Numbering
# can't repeat: allocate_boot_no takes the higher of the counter and the highest record, and the
# highest records are the ones kept (on GAMES the boot's log number, which only goes up). The result, in ROTATE_NAME
# (games_rotation or log_rotation) on tmpfs, is in the next record.
rotate_logs() {
    local f nos n k lo hi mid c v removed t0
    [ -e "$RUN_DIR/$ROTATE_NAME" ] && return 0
    [ -e "$RUN_DIR/t_settled" ] || return 0
    [ -e "$RUN_DIR/shutting_down" ] && return 0
    is_uint "$BOOT_NO" || return 0
    uptime_now; to_ms "$UPTIME_NOW"; t0=$MS
    # The other boots' numbers, each once.
    nos=' '
    n=0
    hi=0
    for f in "$REC_DIR/$REC_PREFIX"-*; do
        [ -f "$f" ] || continue
        record_no "${f##*/}" || continue
        [ "$REC_NO" = "$BOOT_NO" ] && continue
        case $nos in *" $REC_NO "*) continue ;; esac
        nos="$nos$REC_NO "
        n=$(( n + 1 ))
        [ "$REC_NO" -gt "$hi" ] && hi=$REC_NO
    done
    # k boots go: the oldest, so that this one and REC_KEEP - 1 others stay.
    k=$(( n - (REC_KEEP - 1) ))
    [ "$k" -gt "$ROTATE_MAX_BOOTS" ] && k=$ROTATE_MAX_BOOTS
    removed=0
    if [ "$k" -gt 0 ]; then
        # The k-th lowest number, by halving the range (at most 30 rounds): lo ends as the
        # lowest value with k numbers at or below it.
        lo=0
        while [ "$lo" -lt "$hi" ]; do
            mid=$(( (lo + hi) / 2 ))
            c=0
            for v in $nos; do [ "$v" -le "$mid" ] && c=$(( c + 1 )); done
            if [ "$c" -ge "$k" ]; then hi=$mid; else lo=$(( mid + 1 )); fi
        done
        for f in "$REC_DIR/$REC_PREFIX"-*; do
            [ -f "$f" ] || continue
            record_no "${f##*/}" || continue
            [ "$REC_NO" = "$BOOT_NO" ] && continue
            [ "$REC_NO" -le "$lo" ] || continue
            rm -f "$f" && removed=$(( removed + 1 ))
        done
    else
        k=0
    fi
    uptime_now; to_ms "$UPTIME_NOW"
    printf 'removed=%s files of %s boots, kept %s boots, keep=%s ms=%s\n' "$removed" "$k" \
        "$(( n - k + 1 ))" "$REC_KEEP" "$(( ${MS:-0} - ${t0:-0} ))" >"$RUN_DIR/$ROTATE_NAME"
}

# record_failed WHY: a write that failed, in the status and in WRITE_FAILED (logger.sh's fallback reason).
record_failed() {
    WRITE_FAILED="$1"
    log_status "FAILED: $1"
}

# mask_net: the record without network details: no network name, plain or in
# hex, no MAC or BSSID (the device's, an access point's, a controller's), no IP address (the device's, the router's,
# a DNS server's, a time server's). PaperPlane's own logs write presence words already (ssid=set, ip=set); what is
# copied as its programs wrote it (ppwifi status, wpa_supplicant's and udhcpc's lines, the file transfer's lines, the
# kernel's, /proc/bus/input/devices) is masked here: key=value addresses and names become key=set (ssid=, the
# status's own line, to its end), a quoted network name <ssid> (to the line's last quote: a name may hold a quote or
# an escaped one), any other MAC address <mac> (also with '_' between its pairs, as BlueZ's object paths name a
# device: dev_AA_BB_...), any other IPv4 address <ip> (also one a full stop ends) and IPv6
# address <ip>, each twice (two addresses one character apart). The RK3326 kernel's pp_sdtune= word (the SD tuning
# cache: it holds the card's CID, with its serial number) becomes pp_sdtune=set, in /proc/cmdline, the kernel's
# "Kernel command line:" line and pstore alike; the kernel and the loader still get the whole word. A ScreenScraper
# request's account details (the menu's scraper never logs one; a second line of defence) become set: its
# sspassword=, devpassword= and devid= values and a query's ?ssid= or &ssid=. A value that is not a name or an address
# (none, -, empty) stays. One sed over the record on tmpfs (BusyBox's, by its path: the root
# links no sed). The menu masks its kernel log on GAMES by the same rules (its src/features/net_mask.c).
mask_net() {
    local v4 v6 h
    v4='(^|[^0-9.])([0-9]{1,3}\.){3}[0-9]{1,3}(\.*([^0-9.]|$))'
    h='[0-9A-Fa-f]{1,4}'
    v6="(^|[^0-9A-Za-z:])(($h:){7}$h|($h(:$h)*)?::($h(:$h)*)?)([^0-9A-Za-z:]|\$)"
    "$BUSYBOX" sed -E \
        -e 's/^(ssid|bssid)=.+/\1=set/' \
        -e 's/(^|[^A-Za-z0-9_])pp_sdtune=[^[:space:]]+/\1pp_sdtune=set/g' \
        -e 's/(^|[^A-Za-z0-9_])(sspassword|devpassword|devid)=[^[:space:]&]+/\1\2=set/g' \
        -e 's/([?&])ssid=[^[:space:]&]+/\1ssid=set/g' \
        -e 's/(^|[^A-Za-z0-9_])((connect_)?ssid_hex|bssid|ip|router|dns|addr|gateway|serverid|server_ip)=[0-9A-Fa-f][^[:space:],;]*/\1\2=set/g' \
        -e "s/SSID ?=? ?'.*'/SSID '<ssid>'/g" \
        -e 's/ssid=".*"/ssid="<ssid>"/g' \
        -e 's/[0-9A-Fa-f]{2}([:_-][0-9A-Fa-f]{2}){5}/<mac>/g' \
        -e "s/$v4/\\1<ip>\\3/g" -e "s/$v4/\\1<ip>\\3/g" \
        -e "s/$v6/\\1<ip>\\8/g" -e "s/$v6/\\1<ip>\\8/g"
}

# write_files WHY [games]: the record's text and csv, with games in GAMES's PaperPlane/logs (logger.sh GAMES_DIR) as
# system-<n>, <n> the boot's log number (logger.sh log_number), else in BOOT's logs/ as boot-<m> (allocate_boot_no).
# Each file under a temporary name, then renamed; on GAMES each synced, then the folder (BOOT's caller syncs and
# unmounts). A failed write removes its temporary file and says why in WRITE_FAILED.
write_files() {
    local fsync
    fsync=
    WRITE_FAILED=
    if [ "${2:-}" = games ]; then
        REC_DIR=$GAMES_DIR/PaperPlane/logs REC_PREFIX=system REC_KEEP=$GAMES_KEEP ROTATE_NAME=games_rotation
        fsync=1
        mkdir -p "$REC_DIR" 2>/dev/null || { record_failed 'cannot create PaperPlane/logs on GAMES'; return 1; }
        log_number "$REC_DIR"
        BOOT_NO=$LOG_NO
        BOOT_NAME=$(printf 'system-%05d' "$BOOT_NO")
    else
        REC_DIR=$BOOT_MNT/logs REC_PREFIX=boot REC_KEEP=$ROTATE_KEEP ROTATE_NAME=log_rotation
        mkdir -p "$REC_DIR" || { record_failed 'cannot create /logs'; return 1; }
        allocate_boot_no || { record_failed 'cannot write boot_count.txt'; return 1; }
    fi

    # Built on tmpfs first: a dmesg failure still leaves everything else.
    compose_txt "$1" 2>&1 | mask_net >"$RECORD_TXT"
    compose_csv "$1" >"$RECORD_CSV" 2>/dev/null

    if ! { cp "$RECORD_TXT" "$REC_DIR/$BOOT_NAME.tmp" && { [ -z "$fsync" ] || sync "$REC_DIR/$BOOT_NAME.tmp"; } \
        && mv -f "$REC_DIR/$BOOT_NAME.tmp" "$REC_DIR/$BOOT_NAME.txt"; }; then
        rm -f "$REC_DIR/$BOOT_NAME.tmp"
        record_failed "cannot write $BOOT_NAME.txt"
        return 1
    fi
    if ! { cp "$RECORD_CSV" "$REC_DIR/$BOOT_NAME.ctmp" && { [ -z "$fsync" ] || sync "$REC_DIR/$BOOT_NAME.ctmp"; } \
        && mv -f "$REC_DIR/$BOOT_NAME.ctmp" "$REC_DIR/$BOOT_NAME.csv"; }; then
        rm -f "$REC_DIR/$BOOT_NAME.ctmp"
        record_failed "cannot write $BOOT_NAME.csv"
        return 1
    fi
    [ -z "$fsync" ] || sync "$REC_DIR"
    if [ "${2:-}" = games ]; then RECORD_DONE="games $BOOT_NAME"; fi
    if [ -n "${RECORD_FALLBACK:-}" ]; then
        log_status "saved $BOOT_NAME ($1) on BOOT: $RECORD_FALLBACK"
    else
        log_status "saved $BOOT_NAME ($1)"
    fi
    rotate_logs
    # The menu's kernel-<n>.txt (its kernel_file.h) go with the records of the same boots.
    if [ "${2:-}" = games ]; then
        REC_PREFIX=kernel ROTATE_NAME=kernel_rotation
        rotate_logs
    fi
    return 0
}
