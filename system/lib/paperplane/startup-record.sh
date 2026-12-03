# Sourced by logger.sh after common.sh: the start-up clock line and the power state of each boot record,
# also the LEDs, the backlight now and the power supply section. POSIX sh plus `local`;
# reads only, after the first frame. Device-neutral but for the GPU modules' names, a device fact
# (PP_GPU_MODULES; none: "none on this device").

# On a test boot, init and boot.sh write "pp_start: <step>" lines to the
# kernel log, which time-stamps them on the same clock as its own lines; the record's dmesg keeps
# them. The menu's own times (frontend_start at_ms, first_frame) are CLOCK_MONOTONIC: clock_mark
# puts one line in the kernel log with that clock's value, so a host reader of the record can place
# the menu's times on the kernel log's clock. Once per boot, after the first frame.
CLOCK_MARK_DONE=$RUN_DIR/clock_mark
# pp_testlog=1 on the kernel command line: the test image's switch for every test-only part of the
# record (measurement only behind test words, off after the test). testlog_on is in common.sh, and
# without the word there is no record but a failure's (common.sh record_on).
TIMER_LIST=${PAPERPLANE_TIMER_LIST:-$PROC/timer_list}
# The power supplies, read only from sysfs, once after the first frame and again at each record.
POWER_DIR=$SYS/class/power_supply
POWER_FIRST=$RUN_DIR/power_state.first

# after_first_frame: true when nothing can be waiting for a first frame any more: the menu has drawn
# (menu_first_draw), the boot gave up (fatal), or it is powering off or rebooting.
after_first_frame() {
    case $RECORD_WHY in
        shutdown-*) return 0 ;;
    esac
    [ -e "$RUN_DIR/menu_first_draw" ] || [ -e "$RUN_DIR/fatal" ]
}

# One kernel-log line with CLOCK_MONOTONIC's value in nanoseconds ("now at N nsecs", the third line
# of /proc/timer_list: Linux 7.2 kernel/time/timer_list.c:255-263, ktime_get()). The kernel stamps
# the line on its log clock a few hundred microseconds at most after the value was taken.
clock_mark() {
    local l1 l2 now
    [ -e "$CLOCK_MARK_DONE" ] && return 0
    after_first_frame || return 0
    : >"$CLOCK_MARK_DONE"
    now=
    { IFS= read -r l1; IFS= read -r l2; IFS= read -r now; } 2>/dev/null <"$TIMER_LIST"
    case $now in
        'now at '*' nsecs') now=${now#now at }; now=${now% nsecs} ;;
    esac
    is_uint "$now" || now=unreadable
    printf '<6>pp_start: clock monotonic_ns=%s\n' "$now" 2>/dev/null >>"$KMSG"
}

# power_lines: one line per entry of /sys/class/power_supply, its name and the values among
# POWER_FILES that it has (an unreadable one as "?"). Reads only; names are never assumed. The
# _avg files are Linux 7.2's rk817 driver's (the A10 Mini V4 and the R36S: no voltage_now or
# current_now); the H700's AXP717 has only the _now ones.
POWER_FILES='status online present voltage_now voltage_avg current_now current_avg capacity'
power_lines() {
    local d f line found
    found=0
    for d in "$POWER_DIR"/*; do
        [ -d "$d" ] || continue
        found=1
        line=${d##*/}
        for f in $POWER_FILES; do
            [ -e "$d/$f" ] || continue
            read_first_line "$d/$f"
            line="$line $f=${LINE:-?}"
        done
        printf '%s\n' "$line"
    done
    [ "$found" = 1 ] || printf 'no entries in %s\n' "${POWER_DIR#$PAPERPLANE_ROOT}"
}

# The power state for the record: "read=<uptime> record=<why>" and power_lines, first as read at
# the first record after the first frame (kept for the boot), then at this record. Never read
# before the first frame.
power_state() {
    if ! after_first_frame; then
        printf 'not read yet (read after the first frame)\n'
        return 0
    fi
    uptime_now
    if [ ! -e "$POWER_FIRST" ]; then
        { printf 'read=%s record=%s\n' "$UPTIME_NOW" "${RECORD_WHY:-?}"; power_lines; } >"$POWER_FIRST"
        cat "$POWER_FIRST"
        return 0
    fi
    cat "$POWER_FIRST"
    printf 'read=%s record=%s\n' "$UPTIME_NOW" "${RECORD_WHY:-?}"
    power_lines
}

# Three more sections of the record, read only, after the first frame. Every
# name comes from listing the sysfs folder; nothing is written there.

# led_lines: one line per entry of /sys/class/leds, its name and those of LED_FILES that it has (an
# unreadable one as "?"). The device tree names a power and a status LED; their sysfs names are
# not assumed.
LED_DIR=$SYS/class/leds
LED_FILES='brightness max_brightness trigger'
led_lines() {
    local d f line found
    if ! after_first_frame; then
        printf 'not read yet (read after the first frame)\n'
        return 0
    fi
    found=0
    for d in "$LED_DIR"/*; do
        [ -d "$d" ] || continue
        found=1
        line=${d##*/}
        for f in $LED_FILES; do
            [ -e "$d/$f" ] || continue
            read_first_line "$d/$f"
            line="$line $f=${LINE:-?}"
        done
        printf '%s\n' "$line"
    done
    [ "$found" = 1 ] || printf 'no entries in %s\n' "${LED_DIR#$PAPERPLANE_ROOT}"
}

# backlight_lines: what boot.sh wrote before the first frame ($RUN_DIR/backlight), then a "now:"
# line per entry of /sys/class/backlight with its scale and actual_brightness, after the first frame.
BACKLIGHT_DIR=$SYS/class/backlight
backlight_lines() {
    local d f line rc found
    cat "$RUN_DIR/backlight"
    rc=$?
    if ! after_first_frame; then
        printf 'now: not read yet (read after the first frame)\n'
        return "$rc"
    fi
    found=0
    for d in "$BACKLIGHT_DIR"/*; do
        [ -d "$d" ] || continue
        found=1
        line="now: ${d#$PAPERPLANE_ROOT}"
        for f in scale actual_brightness; do
            [ -e "$d/$f" ] || continue
            read_first_line "$d/$f"
            line="$line $f=${LINE:-?}"
        done
        printf '%s\n' "$line"
    done
    [ "$found" = 1 ] || printf 'now: no entries in %s\n' "${BACKLIGHT_DIR#$PAPERPLANE_ROOT}"
    return "$rc"
}

# power_supply_lines: the "power supply" section. Each entry of /sys/class/power_supply as listed,
# its type, and by type: Battery capacity, status and its voltage (voltage_avg where the driver has
# it, else voltage_now, under the file's own name); any other type online. The RG SP's entries are
# axp20x-usb (type USB) and battery (type Battery, voltage_now only). A device
# whose facts list fixed files (PP_RECORD_SUPPLIES, the A10 Mini V4 and the R36S) gets those instead
# (boot-record.sh power_supply_values).
power_supply_lines() {
    local d f files found
    if ! after_first_frame; then
        printf 'not read yet (read after the first frame)\n'
        return 0
    fi
    found=0
    for d in "$POWER_DIR"/*; do
        [ -d "$d" ] || continue
        found=1
        read_first_line "$d/type"
        printf '%s/type=%s\n' "${d##*/}" "$LINE"
        case $LINE in
            Battery)
                files='capacity status voltage_now'
                [ -e "$d/voltage_avg" ] && files='capacity status voltage_avg'
                ;;
            *) files=online ;;
        esac
        for f in $files; do
            read_first_line "$d/$f"
            printf '%s/%s=%s\n' "${d##*/}" "$f" "$LINE"
        done
    done
    [ "$found" = 1 ] || printf 'no entries in %s\n' "${POWER_DIR#$PAPERPLANE_ROOT}"
}

# Two more sections, read only, after the first frame. logger.sh
# calls games_sections once, after 'sound card 0'. Names come from listing the folders; nothing is
# written to sysfs or debugfs, and debugfs is never mounted here: it is read only if it is already
# mounted (logger.sh's clock_lines mounts it before this runs).
DEBUGFS_DIR=$SYS/kernel/debug
games_sections() {
    section 'gpu (read only, after the first frame)' gpu_lines
    section 'sound: DAPM widgets (debugfs asoc, read only, after the first frame)' dapm_lines
}

# gpu_lines: /dev/dri, each DRM device's driver (its uevent), the GPU's devfreq entries if any, the
# GPU lines of the clock tree, CMA, each thermal zone's type and temperature (millidegrees C), and
# the GPU modules if loaded (their /proc/modules names are the device's fact PP_GPU_MODULES; the RG SP:
# panfrost, gpu_sched, drm_shmem_helper).
gpu_lines() {
    local d f line found mods
    if ! after_first_frame; then
        printf 'not read yet (read after the first frame)\n'
        return 0
    fi
    device_facts
    printf -- '-- /dev/dri\n'
    ls -l "$DEV/dri" 2>&1
    printf -- '-- /sys/class/drm\n'
    found=0
    for d in "$SYS"/class/drm/card* "$SYS"/class/drm/renderD*; do
        [ -e "$d" ] || continue
        found=1
        line=${d##*/}
        if [ -r "$d/device/uevent" ]; then
            while IFS= read -r f; do
                case $f in
                    DRIVER=*|OF_NAME=*) line="$line ${f%%=*}=${f#*=}" ;;
                esac
            done <"$d/device/uevent"
        fi
        printf '%s\n' "$line"
    done
    [ "$found" = 1 ] || printf 'no card or render node\n'
    printf -- '-- /sys/class/devfreq\n'
    found=0
    for d in "$SYS"/class/devfreq/*; do
        [ -d "$d" ] || continue
        found=1
        line=${d##*/}
        for f in governor cur_freq min_freq max_freq; do
            [ -e "$d/$f" ] || continue
            read_first_line "$d/$f"
            line="$line $f=${LINE:-?}"
        done
        printf '%s\n' "$line"
    done
    [ "$found" = 1 ] || printf 'no entries\n'
    printf -- '-- clk_summary, gpu lines\n'
    if ! is_mounted /sys/kernel/debug; then
        printf 'debugfs not mounted\n'
    elif [ -r "$DEBUGFS_DIR/clk/clk_summary" ]; then
        grep -E -e '-----|enable|gpu' "$DEBUGFS_DIR/clk/clk_summary"
    else
        printf 'no clk_summary\n'
    fi
    printf -- '-- /proc/meminfo, CMA\n'
    grep -E '^Cma(Total|Free):' "$PROC/meminfo" 2>/dev/null || printf 'no Cma lines\n'
    printf -- '-- thermal zones (temp in millidegrees C)\n'
    found=0
    for d in "$SYS"/class/thermal/thermal_zone*; do
        [ -d "$d" ] || continue
        found=1
        read_first_line "$d/type"
        line="${d##*/} type=${LINE:-?}"
        read_first_line "$d/temp"
        printf '%s temp=%s\n' "$line" "${LINE:-?}"
    done
    [ "$found" = 1 ] || printf 'no thermal zones\n'
    printf -- '-- GPU modules (/proc/modules)\n'
    mods=
    for f in ${PP_GPU_MODULES:-}; do mods="$mods${mods:+|}$f"; done
    if [ -z "$mods" ]; then
        printf 'none on this device\n'
    else
        grep -E "^($mods) " "$PROC/modules" 2>/dev/null || printf 'none loaded\n'
    fi
    return 0
}

# dapm_lines: for each DAPM folder of each ASoC card and component in debugfs, its bias level and
# the first line of each widget file ("<widget>: On|Off  in N out M ..."; Linux 7.2
# sound/soc/soc-dapm.c dapm_widget_power_read_file). Only if debugfs is mounted already.
dapm_lines() {
    local d w found
    if ! after_first_frame; then
        printf 'not read yet (read after the first frame)\n'
        return 0
    fi
    if ! is_mounted /sys/kernel/debug; then
        printf 'debugfs not mounted: nothing read (mounting it is not done here)\n'
        return 0
    fi
    [ -d "$DEBUGFS_DIR/asoc" ] || { printf 'no asoc folder in debugfs\n'; return 0; }
    found=0
    for d in "$DEBUGFS_DIR"/asoc/*/dapm "$DEBUGFS_DIR"/asoc/*/*/dapm; do
        [ -d "$d" ] || continue
        found=1
        printf -- '-- %s\n' "${d#$DEBUGFS_DIR/asoc/}"
        for w in "$d"/*; do
            [ -f "$w" ] || continue
            read_first_line "$w"
            if [ "${w##*/}" = bias_level ]; then
                printf 'bias_level: %s\n' "$LINE"
            else
                printf '%s\n' "$LINE"
            fi
        done
    done
    [ "$found" = 1 ] || printf 'no dapm folders\n'
    return 0
}
