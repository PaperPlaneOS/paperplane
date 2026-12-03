#!/bin/sh
# udhcpc's script (BusyBox udhcpc -s): deconfig, bound, renew, leasefail, nak. The address
# and default route go on the interface with BusyBox ip; DNS goes to run/ppwifi/resolv.conf,
# which the read-only /etc/resolv.conf links to. One log line per lease.

LIB=${PAPERPLANE_LIB:-/lib/paperplane}
. "$LIB/common.sh"

R=${PPWIFI_RUN:-$PAPERPLANE_ROOT/run/ppwifi}
PIDPROC=${PPWIFI_PIDPROC:-/proc}
LOG=$RUN_DIR/wifi.log
dev=${interface:-wlan0}
IP=${PPWIFI_IP:-ip}
ev=${1:-}

up=
read -r up _ 2>/dev/null <"$PIDPROC/uptime"
# In ms, as ppwifi logs: /proc/uptime has two decimals.
case $up in *.??) up=${up%.*}${up#*.}0 ;; esac

# udhcpc gives the prefix as $mask; older ones only the dotted $subnet.
prefix() {
    local bits o
    if is_uint "${mask:-}"; then PREFIX=$mask; return; fi
    bits=0
    local IFS=.
    for o in ${subnet:-255.255.255.0}; do
        case $o in
            255) bits=$(( bits + 8 )) ;; 254) bits=$(( bits + 7 )) ;; 252) bits=$(( bits + 6 )) ;;
            248) bits=$(( bits + 5 )) ;; 240) bits=$(( bits + 4 )) ;; 224) bits=$(( bits + 3 )) ;;
            192) bits=$(( bits + 2 )) ;; 128) bits=$(( bits + 1 )) ;;
        esac
    done
    PREFIX=$bits
}

# For the log, what the link did while DHCP waited:
# ms since this udhcpc started (ppwifi's run/ppwifi/udhcpc_start), the interface's packet counts
# (did anything come from the access point at all), the frames sent since udhcpc started
# (tx_dhcp: on a lease, the discovers and one request, so 2 means the first discover was
# answered), and after a failed round the link
# as wpa_cli last reported it. Files only, no fork: udhcpc waits for this script.
link_facts() {
    local s rx tx st k v
    read_first_line "$R/udhcpc_start"; s=$LINE
    FACTS=
    is_uint "$s" && is_uint "$up" && FACTS=" ms=$(( up - s ))"
    read_first_line "$SYS/class/net/$dev/statistics/rx_packets"; rx=$LINE
    read_first_line "$SYS/class/net/$dev/statistics/tx_packets"; tx=$LINE
    FACTS="$FACTS rx=${rx:-?} tx=${tx:-?}"
    # Frames sent since udhcpc started (ppwifi start_udhcpc): the discovers, then the request.
    read_first_line "$R/udhcpc_tx"
    is_uint "$LINE" && is_uint "$tx" && FACTS="$FACTS tx_dhcp=$(( tx - LINE ))"
    [ "${1:-}" = more ] || return 0
    st=
    if [ -r "$R/link" ]; then
        while IFS='=' read -r k v; do [ "$k" = wpa_state ] && st=$v; done <"$R/link"
    fi
    FACTS="$FACTS link=${st:-?}"
}

case $ev in
    deconfig)
        # Nothing to undo without a lease: udhcpc runs this before its first discover (dhcpc.c),
        # which now goes out at association, so it returns at once.
        [ -e "$R/lease" ] || exit 0
        "$IP" -4 addr flush dev "$dev" 2>/dev/null
        rm -f "$R/lease"
        : >"$R/resolv.conf"
        ;;
    bound|renew)
        prefix
        "$IP" -4 addr flush dev "$dev"
        "$IP" -4 addr add "$ip/$PREFIX" ${broadcast:+broadcast "$broadcast"} dev "$dev"
        n=0
        while [ "$n" -lt 4 ] && "$IP" -4 route del default dev "$dev" 2>/dev/null; do n=$(( n + 1 )); done
        set -- ${router:-}
        [ -n "${1:-}" ] && "$IP" -4 route add default via "$1" dev "$dev"
        {
            [ -n "${domain:-}" ] && printf 'search %s\n' "$domain"
            for d in ${dns:-}; do printf 'nameserver %s\n' "$d"; done
        } >"$R/resolv.conf.tmp" && mv -f "$R/resolv.conf.tmp" "$R/resolv.conf"
        printf 'ip=%s/%s\nrouter=%s\ndns=%s\nlease=%s\n' "$ip" "$PREFIX" "${router:-}" "${dns:-}" "${lease:-}" \
            >"$R/lease.tmp" && mv -f "$R/lease.tmp" "$R/lease"
        FACTS=
        [ "$ev" = bound ] && link_facts
        # No address in the log (it is copied into the boot record): presence words only.
        rt=none
        [ -n "${router:-}" ] && rt=set
        printf '%s dhcp %s ip=set prefix=%s router=%s lease_s=%s%s\n' "${up:-?}" "$ev" "$PREFIX" "$rt" "${lease:-?}" \
            "$FACTS" >>"$LOG"
        ;;
    leasefail|nak)
        link_facts more
        printf '%s dhcp %s%s\n' "${up:-?}" "$ev" "$FACTS" >>"$LOG"
        ;;
esac
# The lease changed: the frontends' summary. Not while Wi-Fi
# stops (udhcpc's release on TERM): the stop writes it once at the end, and adds nothing here.
read_first_line "$R/state"
case $ev:$LINE in
    deconfig:on|bound:on|renew:on|deconfig:starting|bound:starting|renew:starting)
        "$LIB/ppwifi" __summary </dev/null >/dev/null 2>&1 ;;
esac
# The file transfer (ppxfer) follows the address: a new one restarts it there, none
# stops it. Detached, and only when it runs (its pid file), so a lease without it costs one stat.
if [ -e "${PPXFER_RUN:-$PAPERPLANE_ROOT/run/ppxfer}/pid" ]; then
    setsid "$LIB/ppxfer" lease </dev/null >/dev/null 2>&1 &
fi
# A new lease: PaperPlane's clock (pptime) asks a time server, detached. It returns
# at once, and does nothing when "Set time automatically" is off or the last good sync is recent.
[ "$ev" = bound ] && "$LIB/pptime" sync lease </dev/null >/dev/null 2>&1
exit 0
