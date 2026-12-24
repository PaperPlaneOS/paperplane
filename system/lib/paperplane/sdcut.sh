# The device's SD power cut for a warm reboot: sourced by shutdown.sh (reboot only) and
# reboottest, never on the boot path. POSIX sh plus `local`; builtins only.
#
# The builder writes SDCUT_CONF from the device data's boot.reboot_sd_powercut (chips/rk3326/chip.json), and only for
# a device that has the field. Without the file a reboot is exactly as before: no cut. The A10 Mini V4 needs it: a
# warm reboot can hang at the SD card without it (powercut.sh).

SDCUT_CONF=${PAPERPLANE_SDCUT_CONF:-$PAPERPLANE_ROOT/etc/paperplane-sd-powercut}

# sdcut_ms_ok VALUE: a cut length the scripts accept, 1-5000 ms, digits only, no leading zero
# (ash reads one as octal in arithmetic).
sdcut_ms_ok() {
    case $1 in ''|0*|*[!0-9]*) return 1 ;; esac
    [ "${#1}" -le 4 ] && [ "$1" -le 5000 ]
}

# sdcut_conf: sets SDCUT_HOST, SDCUT_DRIVER and SDCUT_MS from the image's file and returns 0, or
# returns 1 with all three empty. SDCUT_BAD says why a file that is there was not used; it is empty
# when there is no file. Values are checked again here, though the builder wrote them, because
# they become a sysfs path and an argument to sleep. SDCUT_REGULATOR: the card's regulator by name,
# for the record only (empty when the file names none); a bad name is not used, and the cut goes on. SDCUT_SECOND: the
# second slot's host, the same.
sdcut_conf() {
    local k v host driver ms reg second
    SDCUT_HOST=; SDCUT_DRIVER=; SDCUT_MS=; SDCUT_BAD=; SDCUT_REGULATOR=; SDCUT_SECOND=
    [ -e "$SDCUT_CONF" ] || return 1
    host=; driver=; ms=; reg=; second=
    while IFS='=' read -r k v || [ -n "$k" ]; do
        case $k in
            host) host=$v ;;
            driver) driver=$v ;;
            ms) ms=$v ;;
            regulator) reg=$v ;;
            second) second=$v ;;
        esac
    done <"$SDCUT_CONF"
    case $host in
        ''|.*|*[!A-Za-z0-9._:-]*) SDCUT_BAD="bad host '$host'"; return 1 ;;
    esac
    case $driver in
        ''|.*|*[!A-Za-z0-9._-]*) SDCUT_BAD="bad driver '$driver'"; return 1 ;;
    esac
    sdcut_ms_ok "$ms" || { SDCUT_BAD="bad ms '$ms'"; return 1; }
    SDCUT_HOST=$host
    SDCUT_DRIVER=$driver
    SDCUT_MS=$ms
    case $reg in .*|*[!A-Za-z0-9._-]*) reg= ;; esac
    SDCUT_REGULATOR=$reg
    case $second in .*|*[!A-Za-z0-9._:-]*) second= ;; esac
    SDCUT_SECOND=$second
    return 0
}
