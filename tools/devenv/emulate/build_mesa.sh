#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Mesa for the emulator (tools/dev emulate): the devices' version (packages/mesa/package.json), but with virgl, the driver
# of QEMU's virtual GPU, in place of Panfrost. Its one library covers the image's own while the emulator runs
# (init.c); no image ever carries it.
#
#   tools/devenv/emulate/build_mesa.sh OUT_DIR      # libgallium-VERSION.so; made again only when its inputs change
#
# Built offline in the SDK image of the devices' Mesa, with the options of tools/build_mesa.sh. Environment: JOBS.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
OUT="${1:?usage: $0 OUT_DIR}"
JOBS="${JOBS:-$(nproc)}"
source_of() { python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["source"][sys.argv[2]])' \
  "$ROOT/packages/mesa/package.json" "$1"; }
VERSION="$(source_of version)"
IMAGE="$(python3 -I "$ROOT/tools/sdk.py" tag glibc games)"
FILE="libgallium-$VERSION.so"
KEY="$({ echo "$IMAGE $(source_of sha256)"; cat "$HERE/build_mesa.sh" "$ROOT/packages/mesa/build-debs.json"; } |
  sha256sum | cut -c1-64)"
if [ -f "$OUT/$FILE" ] && [ "$(cat "$OUT/mesa.key" 2>/dev/null)" = "$KEY" ]; then exit 0; fi

mkdir -p "$OUT"
rm -f "$OUT/mesa.key" "$OUT"/libgallium-*.so
python3 -I "$ROOT/tools/sdk.py" image glibc games >/dev/null
SRC="$ROOT/work/src/mesa-$VERSION"
mkdir -p "$SRC"
python3 -I "$ROOT/tools/fetch.py" get --url "$(source_of url)" --out "$SRC/mesa-$VERSION.tar.xz" \
  --sha256 "$(source_of sha256)"
DEBS="$OUT/glvnd-dev"
cp "$ROOT/packages/mesa/build-debs.json" "$OUT/build-debs.json"  # a copy: the script writes its paths into it
LIBS_MANIFEST="$OUT/build-debs.json" OUT_ROOT="$DEBS" "$ROOT/tools/fetch_debian_set.sh" >/dev/null
GLVND="$DEBS/root"
CURRENT="pp-emulate-mesa-$$"
trap 'docker stop -t 0 "$CURRENT" >/dev/null 2>&1 || true' EXIT
echo "== the emulator's graphics driver: Mesa $VERSION, $JOBS jobs (once; log: $OUT/mesa.log)"
docker run --rm --name "$CURRENT" --pull=never --platform linux/arm64 --network none -v "$SRC:/src:ro" \
  -v "$GLVND:/glvnd-dev:ro" -v "$OUT:/out" -e V="$VERSION" -e JOBS="$JOBS" -e LC_ALL=C.UTF-8 "$IMAGE" bash -euc '
    mkdir /build && cd /build
    tar -xJf "/src/mesa-$V.tar.xz"
    cp -a /glvnd-dev/usr/. /usr/
    meson setup b "mesa-$V" --prefix=/usr --libdir=lib/aarch64-linux-gnu --buildtype=plain -Db_ndebug=true \
      --wrap-mode=nodownload -Dc_args=-O2 -Dcpp_args=-O2 -Dgallium-drivers=virgl -Dvulkan-drivers= -Dplatforms= \
      -Degl=enabled -Dgbm=enabled -Dgles2=enabled -Dgles1=enabled -Dopengl=true -Dglx=disabled -Dglvnd=enabled \
      -Dllvm=disabled -Dspirv-tools=disabled -Dtools= -Dgallium-va=disabled -Dgallium-rusticl=false -Dteflon=false \
      -Dperfetto=false -Dxmlconfig=disabled -Dexpat=disabled -Dzstd=disabled -Dzlib=enabled -Dshader-cache=enabled \
      -Dvalgrind=disabled -Dlibunwind=disabled -Dlmsensors=disabled -Ddisplay-info=disabled -Dbuild-tests=false \
      -Dhtml-docs=disabled -Dallow-fallback-for=
    ninja -C b -j"$JOBS"
    DESTDIR=/i meson install -C b --no-rebuild --strip
    cp "/i/usr/lib/aarch64-linux-gnu/libgallium-$V.so" /out/
  ' > "$OUT/mesa.log" 2>&1 </dev/null || { tail -n 30 "$OUT/mesa.log" >&2; exit 1; }
echo "$KEY" > "$OUT/mesa.key"
