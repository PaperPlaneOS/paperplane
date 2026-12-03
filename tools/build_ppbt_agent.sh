#!/bin/bash
# ppbt-agent (packages/ppbt-agent/ppbt-agent.c), the H700 images' Bluetooth helper, built twice with
# the image's toolchain and compared: Debian trixie's gcc 14.2 and glibc 2.41 in PaperPlane's games container
# (the glibc SDK's set games, sdk/glibc: the snapshot of the games set's glibc), linked against the shipped libdbus-1.so.3.
#
#   tools/build_ppbt_agent.sh         build into work/ppbt-agent/out/ppbt-agent (+ toolchain.txt), print its sha256
#
# Inputs (read only, not in git): work/h700-bt-libs/root (packages/debian-sets/bt-libs.json: libdbus-1.so.3 and what it
# needs, for the link) and work/ppbt-agent/sysroot/root (packages/ppbt-agent/build-debs.json: libdbus-1-dev's
# headers), both from tools/fetch_debian_set.sh. The container runs with --rm and --network none; nothing is pruned.
# The result's sha256 and size are pinned in the device manifests' bluetooth.agent; the image builder checks them.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
W="$ROOT/work/ppbt-agent"
LIBS="${BT_LIBS:-$ROOT/work/h700-bt-libs/root}"
DEV="${BT_AGENT_SYSROOT:-$W/sysroot/root}"
IMAGE="$(python3 -I "$ROOT/tools/sdk.py" image glibc games)"
[ -f "$LIBS/usr/lib/aarch64-linux-gnu/libdbus-1.so.3" ] || { echo "no $LIBS (LIBS_MANIFEST=packages/debian-sets/bt-libs.json tools/fetch_debian_set.sh)" >&2; exit 1; }
[ -f "$DEV/usr/include/dbus-1.0/dbus/dbus.h" ] || { echo "no $DEV (LIBS_MANIFEST=packages/ppbt-agent/build-debs.json tools/fetch_debian_set.sh)" >&2; exit 1; }

for run in a b; do
  rm -rf "$W/build-$run"
  mkdir -p "$W/build-$run"
  docker run --rm --pull=never --platform linux/arm64 --network none -v "$ROOT/packages/ppbt-agent:/src:ro" \
    -v "$LIBS:/libs:ro" -v "$DEV:/dev-root:ro" -v "$W/build-$run:/out" "$IMAGE" bash -euc '
      mkdir -p /tmp/b && cp /src/ppbt-agent.c /tmp/b/ && cd /tmp/b
      L=/libs/usr/lib/aarch64-linux-gnu
      gcc -std=gnu11 -O2 -mcpu=cortex-a53 -Wall -Wextra -Werror -fPIE -pie -D_FORTIFY_SOURCE=2 -fstack-protector-strong \
        -ffile-prefix-map=/tmp/b=. -I/dev-root/usr/include/dbus-1.0 \
        -I/dev-root/usr/lib/aarch64-linux-gnu/dbus-1.0/include -o ppbt-agent ppbt-agent.c \
        -Wl,--build-id=none -Wl,-z,relro,-z,now -Wl,--as-needed -L"$L" -Wl,-rpath-link,"$L" -l:libdbus-1.so.3 -s
      cp ppbt-agent /out/
      dpkg-query -W -f "\${Package} \${Version}\n" gcc-14 libc6-dev binutils >/out/toolchain.txt'
done
cmp "$W/build-a/ppbt-agent" "$W/build-b/ppbt-agent" || { echo "the two builds differ" >&2; exit 1; }
cmp "$W/build-a/toolchain.txt" "$W/build-b/toolchain.txt"
mkdir -p "$W/out"
cp "$W/build-a/ppbt-agent" "$W/build-a/toolchain.txt" "$W/out/"
rm -rf "$W/build-a" "$W/build-b"
echo "ppbt-agent: built twice, identical: $(shasum -a 256 "$W/out/ppbt-agent" | cut -d' ' -f1) $(wc -c <"$W/out/ppbt-agent" | tr -d ' ') bytes"
