#!/bin/sh
# Bring-up images only (tools/build_bringup_a133p.py): a root shell on the USB-C port, as a USB serial device
# (/dev/ttyACM0 on a Linux computer), for a board whose screen or keys do not work yet. It has no password.

G=/sys/kernel/config/usb_gadget/pp
log() { printf 'pp_usb: %s\n' "$*" >>/dev/kmsg 2>/dev/null; }

grep -q ' /sys/kernel/config ' /proc/mounts || mount -t configfs configfs /sys/kernel/config || { log "no configfs"; exit 1; }
n=0
while [ -z "$(ls /sys/class/udc 2>/dev/null)" ] && [ "$n" -lt 20 ]; do sleep 0.5; n=$(( n + 1 )); done
UDC=$(ls /sys/class/udc 2>/dev/null | head -n 1)
[ -n "$UDC" ] || { log "no USB device controller"; exit 1; }

mkdir -p "$G/strings/0x409" "$G/configs/c.1/strings/0x409" "$G/functions/acm.usb0" || { log "gadget setup failed"; exit 1; }
# Linux's own IDs for a CDC ACM gadget (Documentation/usb/gadget_serial.rst).
echo 0x0525 >"$G/idVendor"
echo 0xa4a7 >"$G/idProduct"
echo PaperPlane >"$G/strings/0x409/manufacturer"
echo 'PaperPlane bring-up console' >"$G/strings/0x409/product"
echo 'serial' >"$G/configs/c.1/strings/0x409/configuration"
ln -s "$G/functions/acm.usb0" "$G/configs/c.1/" 2>/dev/null
echo "$UDC" >"$G/UDC" || { log "binding to $UDC failed"; exit 1; }
log "console on $UDC"
while :; do
    setsid /bin/busybox getty -n -l /bin/sh -L 115200 ttyGS0 vt100
    sleep 1
done
