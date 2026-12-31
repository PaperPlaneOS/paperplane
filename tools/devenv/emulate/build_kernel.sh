#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# The two files tools/dev emulate starts an image with: a kernel for QEMU's "virt" machine (kernel.config and
# the patches here, on the Linux source packages/linux/package.json pins) and the small first program of its
# start-up archive (init.c here).
#
#   tools/devenv/emulate/build_kernel.sh OUT_DIR      # Image and init; each is made again only when its inputs change
#
# Built offline in a container of its own (Dockerfile here). Environment: JOBS (default: every processor).
# OUT_DIR is the emulator's own folder: nothing the image builder reads.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
OUT="${1:?usage: $0 OUT_DIR}"
JOBS="${JOBS:-$(nproc)}"
IMAGE="pp-emulate-cc:$(sha256sum < "$HERE/Dockerfile" | cut -c1-12)"
source_of() { python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["source"][sys.argv[2]])' \
  "$ROOT/packages/linux/package.json" "$1"; }
VERSION="$(source_of version)"
PATCHES="$ROOT/packages/linux/patches"
stamp() { { echo "$IMAGE $VERSION"; cat "$@"; } | sha256sum | cut -c1-64; }
KERNEL_KEY="$(stamp "$HERE/kernel.config" "$HERE"/*.patch "$PATCHES"/0007-*.patch "$HERE/build_kernel.sh")"
INIT_KEY="$(stamp "$HERE/init.c" "$HERE/build_kernel.sh")"
current() { [ -f "$OUT/$1" ] && [ "$(cat "$OUT/$1.key" 2>/dev/null)" = "$2" ]; }
if current Image "$KERNEL_KEY" && current init "$INIT_KEY"; then exit 0; fi

mkdir -p "$OUT"
docker image inspect "$IMAGE" >/dev/null 2>&1 || docker build -q -t "$IMAGE" - < "$HERE/Dockerfile" >/dev/null
CURRENT="pp-emulate-kernel-$$"
trap 'docker stop -t 0 "$CURRENT" >/dev/null 2>&1 || true' EXIT
sdk() { docker run --rm --name "$CURRENT" --pull=never --network none "$@" </dev/null; }

if ! current init "$INIT_KEY"; then
  rm -f "$OUT/init.key"
  sdk -v "$HERE:/in:ro" -v "$OUT:/out" "$IMAGE" \
    aarch64-linux-gnu-gcc -std=gnu11 -O2 -Wall -Wextra -Werror -static -s -o /out/init /in/init.c
  echo "$INIT_KEY" > "$OUT/init.key"
fi

if ! current Image "$KERNEL_KEY"; then
  rm -f "$OUT/Image.key"
  SRC="$ROOT/work/src/linux-$VERSION"
  mkdir -p "$SRC"
  python3 -I "$ROOT/tools/fetch.py" get --url "$(source_of url)" --out "$SRC/linux-$VERSION.tar.xz" \
    --sha256 "$(source_of sha256)"
  echo "== the emulator's kernel: Linux $VERSION, $JOBS jobs (once; log: $OUT/build.log)"
  sdk -v "$SRC:/src:ro" -v "$PATCHES:/patches:ro" \
    -v "$HERE:/in:ro" -v "$OUT:/out" -e JOBS="$JOBS" -e V="$VERSION" -e LC_ALL=C.UTF-8 \
    -e KBUILD_BUILD_USER=paperplane -e KBUILD_BUILD_HOST=emulate "$IMAGE" bash -euc '
      mkdir /build && cd /build
      tar -xJf "/src/linux-$V.tar.xz"
      cd "linux-$V"
      for p in /patches/0007-*.patch /in/*.patch; do patch -p1 < "$p"; done
      export ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu-
      make -s KCONFIG_ALLCONFIG=/in/kernel.config allnoconfig
      cp .config /out/config
      missing="$(grep -E "^CONFIG_|^# CONFIG_.* is not set" /in/kernel.config | grep -vxFf .config || true)"
      [ -z "$missing" ] || { echo "kernel.config lines that did not take:"; echo "$missing"; exit 1; }
      make -j"$JOBS" Image
      cp arch/arm64/boot/Image /out/Image
    ' > "$OUT/build.log" 2>&1 || { tail -n 30 "$OUT/build.log" >&2; exit 1; }
  echo "$KERNEL_KEY" > "$OUT/Image.key"
fi
