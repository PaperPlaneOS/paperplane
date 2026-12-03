#!/bin/sh
# wpa_cli's action script (ppwifi starts "wpa_cli -a" with it): IFACE EVENT. On CONNECTED it
# records the network for "ppwifi status", then "ppwifi __connected" starts DHCP (dhcp_check in
# ppwifi: udhcpc starts, starts again, or renews). One log line per event. Nothing here may
# block for long: wpa_cli waits. "ppwifi __connected" never waits for ppwifi's lock.

LIB=${PAPERPLANE_LIB:-/lib/paperplane}
. "$LIB/common.sh"

R=${PPWIFI_RUN:-$PAPERPLANE_ROOT/run/ppwifi}
BIN=${PPWIFI_BIN:-$PAPERPLANE_ROOT/usr/sbin}
PIDPROC=${PPWIFI_PIDPROC:-/proc}
LOG=$RUN_DIR/wifi.log

up=
read -r up _ 2>/dev/null <"$PIDPROC/uptime"
# In ms, as ppwifi logs: /proc/uptime has two decimals.
case $up in *.??) up=${up%.*}${up#*.}0 ;; esac
iface=${1:-wlan0}

case ${2:-} in
    CONNECTED)
        "$BIN/wpa_cli" -p "$R/wpa" -i "$iface" status </dev/null >"$R/link.tmp" 2>/dev/null
        state=; ssid=; bssid=; id=
        while IFS='=' read -r k v; do
            case $k in
                wpa_state) state=$v ;;
                ssid) ssid=$v ;;
                bssid) bssid=$v ;;
                id) id=$v ;;
            esac
        done <"$R/link.tmp"
        # The name as bytes, in hex, for frontends: status prints it escaped (printf_encode),
        # the saved network's ssid is "text" (bytes 32-126 only) or already hex (wpa_supplicant
        # 2.12 config.c wpa_config_write_string).
        hex=
        if is_uint "${id:-${WPA_ID:-}}"; then
            v=$("$BIN/wpa_cli" -p "$R/wpa" -i "$iface" get_network "${id:-$WPA_ID}" ssid </dev/null 2>/dev/null)
            case $v in
                \"*\") v=${v#\"}; v=${v%\"}; hex=$(printf '%s' "$v" | od -An -tx1 -v | tr -d ' \n') ;;
                *[!0-9a-f]*|'') ;;
                *) hex=$v ;;
            esac
        fi
        printf 'wpa_state=%s\nssid=%s\nbssid=%s\nssid_hex=%s\n' "${state:-COMPLETED}" "$ssid" "$bssid" "$hex" >"$R/link.tmp"
        mv -f "$R/link.tmp" "$R/link"
        # The access point by the order it was first met this boot (ap=1, ap=2), never its
        # address: the log is copied to the card. run/ppwifi/aps (tmpfs) keeps the order.
        ap=0 n=0
        if [ -n "$bssid" ]; then
            [ -f "$R/aps" ] && while read -r v; do
                n=$((n + 1))
                [ "$v" = "$bssid" ] && { ap=$n; break; }
            done <"$R/aps"
            [ "$ap" = 0 ] && printf '%s\n' "$bssid" >>"$R/aps" && ap=$((n + 1))
        fi
        printf '%s connected id=%s ap=%s\n' "${up:-?}" "${WPA_ID:-?}" "$ap" >>"$LOG"
        # DHCP, then the summary.
        "$LIB/ppwifi" __connected </dev/null >/dev/null 2>&1
        ;;
    DISCONNECTED)
        printf 'wpa_state=DISCONNECTED\n' >"$R/link.tmp" && mv -f "$R/link.tmp" "$R/link"
        printf '%s disconnected\n' "${up:-?}" >>"$LOG"
        read_first_line "$R/state"
        [ "$LINE" = on ] && "$LIB/ppwifi" __summary </dev/null >/dev/null 2>&1
        ;;
esac
exit 0
