# Sourced by logger.sh after startup-record.sh: the record's sleep sections, in the spelling a host
# reader of the record reads. logger.sh calls sleep_sections once per record,
# after games_sections. POSIX sh plus `local`; reads only, never before the first frame
# (after_first_frame, startup-record.sh), so nothing here is on the first-frame path. Nothing is
# written to sysfs or /dev/mem: /dev/mem is only read, by BusyBox devmem, the suspend stub's words
# once per boot. The stub's register addresses and the Wi-Fi host's node are the device's facts
# (PP_SLEEP_STUB_REGS, PP_WIFI_HOST_NODE; the RG SP: 13 words, soc/mmc@4021000); without them those
# sections say "none on this device" and read nothing.

POWER_SYS=$SYS/power
WAKEUP_DIR=$SYS/class/wakeup
SLEEP_FIRST=$RUN_DIR/sleep_state.first
STUB_RECORD=$RUN_DIR/stub_registers
# The suspend stub's RTC general purpose registers, PP_SLEEP_STUB_REGS (the RG SP's; from
# stub 712653d src/stub.h, main.c, lib.c; U-Boot and TF-A do not use them). They
# survive a reset, so the first read of a boot tells how the last sleep before it ended.
# The Wi-Fi host's device tree node under /proc/device-tree, PP_WIFI_HOST_NODE (the RG SP's:
# /soc/mmc@4021000, alias mmc2, from PaperPlane's built device tree).
WIFI_SUMMARY=$PAPERPLANE_ROOT/run/ppwifi/summary

sleep_sections() {
    local first last a
    device_facts
    first=
    last=
    for a in ${PP_SLEEP_STUB_REGS:-}; do first=${first:-$a}; last=$a; done
    section 'sleep state (/sys/power, wakeup sources, interrupts; read only)' sleep_state
    section "suspend stub registers (${first:+RTC $first-$last, }read once per boot)" stub_registers
    section 'wifi host (device tree, read only)' wifi_host
    [ -r "$WIFI_DEVICE_CONF" ] && section 'wifi summary' wifi_summary
    return 0
}

# sleep_value FILE: sets VALUE to the file's first line; "?" when it cannot be read, "-" when empty.
sleep_value() {
    if [ ! -r "$1" ]; then
        VALUE='?'
        return 0
    fi
    VALUE=
    IFS= read -r VALUE <"$1" 2>/dev/null || :
    [ -n "$VALUE" ] || VALUE=-
}

# One read: /sys/power, every suspend_stats file, every wakeup source (name last), the whole
# /proc/interrupts, each line after "irq ".
sleep_read() {
    local f d line ev wk ac
    uptime_now
    printf 'read=%s record=%s\n' "$UPTIME_NOW" "${RECORD_WHY:-?}"
    for f in mem_sleep state pm_async; do
        sleep_value "$POWER_SYS/$f"
        printf '%s=%s\n' "$f" "$VALUE"
    done
    # Linux 7.2 kernel/power/main.c: the file exists with CONFIG_PM_SLEEP_DEBUG, and a read
    # fails (ENODATA) while no wakeup interrupt is recorded.
    if [ -e "$POWER_SYS/pm_wakeup_irq" ]; then
        line=
        IFS= read -r line <"$POWER_SYS/pm_wakeup_irq" 2>/dev/null || :
        printf 'pm_wakeup_irq=%s\n' "${line:-none}"
    else
        printf 'pm_wakeup_irq=absent\n'
    fi
    for f in "$POWER_SYS"/suspend_stats/*; do
        [ -f "$f" ] || continue
        sleep_value "$f"
        printf 'suspend_stats/%s=%s\n' "${f##*/}" "$VALUE"
    done
    for d in "$WAKEUP_DIR"/wakeup*; do
        [ -d "$d" ] || continue
        sleep_value "$d/event_count"; ev=$VALUE
        sleep_value "$d/wakeup_count"; wk=$VALUE
        sleep_value "$d/active_count"; ac=$VALUE
        sleep_value "$d/name"
        printf 'wakeup %s event_count=%s wakeup_count=%s active_count=%s name=%s\n' "${d##*/}" "$ev" "$wk" "$ac" "$VALUE"
    done
    if [ -r "$PROC/interrupts" ]; then
        while IFS= read -r line; do
            printf 'irq %s\n' "$line"
        done <"$PROC/interrupts"
    else
        printf 'interrupts=unreadable\n'
    fi
}

# The kernel's PM lines and pp-0004's resume line, as dmesg prints them.
sleep_kernel_lines() {
    dmesg 2>/dev/null | grep -e 'PM: ' -e 'pp_boot: resume'
    return 0
}

# The section: the first read after the first frame, kept for the boot, then the current read
# (none more at the first record), then the kernel's PM lines.
sleep_state() {
    if ! after_first_frame; then
        printf 'not read yet (read after the first frame)\n'
        return 0
    fi
    if [ ! -e "$SLEEP_FIRST" ]; then
        sleep_read >"$SLEEP_FIRST"
        cat "$SLEEP_FIRST"
    else
        cat "$SLEEP_FIRST"
        sleep_read
    fi
    sleep_kernel_lines
}

# The stub words (13 on the RG SP), read once per boot at the first record after the first frame
# with BusyBox devmem (read only), kept for the boot's later records. suspends_before_read:
# suspend_stats success + fail at the read; above 0, they describe a sleep of this boot.
stub_registers() {
    local a v s f
    if ! after_first_frame; then
        printf 'not read yet (read after the first frame)\n'
        return 0
    fi
    device_facts
    if [ -z "${PP_SLEEP_STUB_REGS:-}" ]; then
        printf 'none on this device\n'
        return 0
    fi
    if [ ! -e "$STUB_RECORD" ]; then
        {
            uptime_now
            printf 'read=%s record=%s\n' "$UPTIME_NOW" "${RECORD_WHY:-?}"
            sleep_value "$POWER_SYS/suspend_stats/success"; s=$VALUE
            sleep_value "$POWER_SYS/suspend_stats/fail"; f=$VALUE
            if is_uint "$s" && is_uint "$f" && [ "${#s}" -le 9 ] && [ "${#f}" -le 9 ]; then
                while [ "${s#0}" != "$s" ]; do s=${s#0}; done
                while [ "${f#0}" != "$f" ]; do f=${f#0}; done
                printf 'suspends_before_read=%s\n' "$(( ${s:-0} + ${f:-0} ))"
            else
                printf 'suspends_before_read=?\n'
            fi
            for a in $PP_SLEEP_STUB_REGS; do
                v=$("$BUSYBOX" devmem "$a" 32 2>/dev/null)
                case $v in
                    0[xX]*) v=${v#0[xX]} ;;
                    *) v= ;;
                esac
                case $v in
                    ''|*[!0-9A-Fa-f]*|?????????*) printf '%s=unreadable\n' "$a" ;;
                    *) printf '%s=0x%08x\n' "$a" "0x$v" ;;
                esac
            done
        } >"$STUB_RECORD"
    fi
    cat "$STUB_RECORD"
}

# The Wi-Fi host's node: present or missing, and its status ("none": no status property, which
# means enabled by device tree rule).
wifi_host() {
    local s node
    device_facts
    if [ -z "${PP_WIFI_HOST_NODE:-}" ]; then
        printf 'none on this device\n'
        return 0
    fi
    node=$PROC/device-tree/$PP_WIFI_HOST_NODE
    if [ ! -d "$node" ]; then
        printf 'node=missing\n'
        return 0
    fi
    printf 'node=present\n'
    if [ -e "$node/status" ]; then
        s=
        IFS= read -r s <"$node/status" 2>/dev/null || :
        s=${s%%[!a-z]*}
        printf 'status=%s\n' "${s:-?}"
    else
        printf 'status=none\n'
    fi
}

# ppwifi's summary for frontends, as it is.
wifi_summary() {
    if [ -r "$WIFI_SUMMARY" ]; then
        cat "$WIFI_SUMMARY"
    else
        printf '(absent: Wi-Fi was not used this boot)\n'
    fi
}
