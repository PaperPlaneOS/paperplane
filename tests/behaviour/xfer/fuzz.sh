#!/bin/sh
# The fuzz run of tests/behaviour/xfer_fuzz.c, inside PaperPlane's Debian build container (glibc, for the
# sanitizers): sh fuzz.sh SECONDS SEED, with the repository on /src (read-only). Prints
# inputs=N, then how many answers of each method and status the whole-connection target gave.
set -eu
mkdir -p /tmp/f/tools/xfer /tmp/f/tests /tmp/root/Roms/GBA /tmp/root/Inbox /tmp/root/PaperPlane/wifi
cp /src/tools/xfer/* /tmp/f/tools/xfer/
cp /src/tests/behaviour/xfer_fuzz.c /tmp/f/tests/
echo hello >/tmp/root/Roms/game.zip
echo secret >/tmp/root/PaperPlane/wifi/wpa_supplicant.conf
cd /tmp/f/tools/xfer && sh embed.sh page_files.h page.html page.css page.js
cd /tmp/f && gcc -std=gnu11 -O1 -g -fsanitize=address,undefined -fno-sanitize-recover=undefined -fno-omit-frame-pointer \
  -Wall -Wno-unused-function -o /tmp/xfer_fuzz tests/xfer_fuzz.c tools/xfer/fileops.c
ASAN_OPTIONS=detect_leaks=1:abort_on_error=1 UBSAN_OPTIONS=print_stacktrace=1 /tmp/xfer_fuzz /tmp/root "$1" "$2"
cat /tmp/xfer-fuzz.log.old /tmp/xfer-fuzz.log 2>/dev/null | awk '$3 ~ /^[A-Z]+$/ {print "answer", $3, $5}' | sort | uniq -c
