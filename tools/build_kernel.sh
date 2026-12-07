#!/bin/bash
# Build one Linux kernel and its device trees for a chip, inside a throwaway arm64 Docker container.
#
#   tools/build_kernel.sh rk3326 g7     # the A10 Mini V4's and the R36S's kernel
#   tools/build_kernel.sh h700 h1       # every H700 device's kernel
#
# The recipe is data: packages/linux/package.json (the source and the shared patches) and
# chips/<chip>/kernel/kernels.json (the chip's patches, values and kernels). tools/kernel_recipe.py checks both and
# writes the plan this script follows. The pinned config must survive olddefconfig unchanged (UPDATE_CONFIG=1 writes
# the result back instead), and every output with a pin must match it, or the build fails.
#
# The container runs with --rm, --network none and a name starting pp-kernel-; nothing else is touched. Build user,
# host, time and path (/build/linux-<version>) are fixed. Output: <OUT_ROOT>/<kernel>/ (Image, Image.gz, Image.lz4,
# .config, modules.tgz, the DTBs, reports, pins.json); REPRO=1 builds again into <OUT_ROOT>/repro/ and compares.
#
# Environment: JOBS (default 12), OUT_ROOT (default the chip's out_dir), REPRO and UPDATE_CONFIG (0 or 1, default 0),
# SRC_DIR (default work/src/linux-<version>).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CHIP="${1:-}"
KERNEL="${2:-}"
JOBS="${JOBS:-12}"
REPRO="${REPRO:-0}"
UPDATE_CONFIG="${UPDATE_CONFIG:-0}"
[ -n "$CHIP" ] && [ -n "$KERNEL" ] || { echo "usage: $0 CHIP KERNEL (a kernel of chips/<chip>/kernel/kernels.json)" >&2; exit 2; }

# The build environment: the glibc SDK with the kernel's build packages (sdk/glibc, set kernel: Debian trixie, arm64,
# packages at one snapshot date), made offline from the download cache by tools/sdk.py when missing.
IMAGE="$(python3 -I "$ROOT/tools/sdk.py" tag glibc kernel)"

PLAN="$(mktemp "${TMPDIR:-/tmp}/pp-kernel-plan.XXXXXX")"
CURRENT=""
cleanup() { [ -z "$CURRENT" ] || docker stop -t 0 "$CURRENT" >/dev/null 2>&1 || true; rm -f "$PLAN"; }
trap cleanup EXIT
python3 -I "$ROOT/tools/kernel_recipe.py" plan "$CHIP" "$KERNEL" "$PLAN"
plan_set() { awk -v k="$1" '$1 == "set" && $2 == k { sub(/^set [^ ]+ /, ""); print }' "$PLAN"; }
VERSION="$(plan_set version)"
OUT_ROOT="${OUT_ROOT:-$ROOT/$(plan_set out_dir)}"
SRC_DIR="${SRC_DIR:-$ROOT/work/src/linux-$VERSION}"
CONFIG="$ROOT/$(awk '$1 == "config" {print $2}' "$PLAN")"
mkdir -p "$OUT_ROOT" "$SRC_DIR"

# The tarball from the download cache (tools/fetch.py: PP_DL; the network only for a file the cache lacks).
python3 -I "$ROOT/tools/fetch.py" get --url "$(plan_set url)" --out "$SRC_DIR/linux-$VERSION.tar.xz" \
  --sha256 "$(plan_set sha256)"

ensure_image() { python3 -I "$ROOT/tools/sdk.py" image glibc kernel >/dev/null; }

# build_one <output dir> <run name>
build_one() {
  local out="$1" run="$2"
  rm -rf "$out"
  mkdir -p "$out"
  cp "$PLAN" "$out/plan.txt"
  CURRENT="pp-kernel-$CHIP-$KERNEL-$run-$$"
  echo "== $CHIP $KERNEL ($run): container $CURRENT, output $out"
  docker run --rm -i --name "$CURRENT" --pull=never --network none --platform linux/arm64 \
    -v "$SRC_DIR:/src:ro" -v "$ROOT/packages/linux/patches:/patches/shared:ro" \
    -v "$ROOT/chips/$CHIP/kernel/patches:/patches/chip:ro" -v "$ROOT/chips/$CHIP/kernel/dts:/dts:ro" \
    -v "$ROOT/chips/$CHIP/kernel:/chip-kernel:ro" \
    -v "$ROOT/devices:/devices:ro" -v "$CONFIG:/pinned.config:ro" -v "$out:/out" \
    -e JOBS="$JOBS" -e LINUX_VERSION="$VERSION" \
    -e KBUILD_BUILD_USER=paperplane -e KBUILD_BUILD_HOST=docker \
    -e KBUILD_BUILD_TIMESTAMP="$(plan_set build_timestamp)" -e KBUILD_BUILD_VERSION=1 \
    -e SOURCE_DATE_EPOCH="$(plan_set source_date_epoch)" -e LC_ALL=C.UTF-8 -e TZ=UTC \
    "$IMAGE" bash -s <<'INNER' 2>&1 | tee "$out/build.log"
set -euo pipefail
start=$(date +%s)
setting() { awk -v k="$1" '$1 == "set" && $2 == k { sub(/^set [^ ]+ /, ""); print }' /out/plan.txt; }
DTS_ARCH="$(setting dts_arch)"
PREFIX="$(setting dts_prefix)"
mkdir -p /build
cd /build
tar -xJf "/src/linux-$LINUX_VERSION.tar.xz"
cd "linux-$LINUX_VERSION"

# The patches: the shared series, then the chip's, in the plan's order.
: > /build/fuzz.found
while read -r what series fuzz p; do
  [ "$what" = patch ] || continue
  echo "== applying $series/$p"
  patch -p1 --fuzz="$fuzz" --no-backup-if-mismatch < "/patches/$series/$p" | tee /build/patch.out
  if [ "$fuzz" = 0 ]; then
    if grep -q 'succeeded at' /build/patch.out; then echo "$p did not land exactly" >&2; exit 1; fi
  else
    awk -v p="$p" '/^patching file/{f=$3} /with fuzz/{print p": "f": "$0}' /build/patch.out >> /build/fuzz.found
  fi
done < /out/plan.txt
sed -n 's/^fuzzed //p' /out/plan.txt > /build/fuzz.expected
if ! diff -u /build/fuzz.expected /build/fuzz.found; then
  echo "fuzzed hunks differ from the recipe's fuzzed_hunks" >&2; exit 1
fi
if find . -name '*.rej' -o -name '*.orig' | grep -q .; then
  echo "leftover .rej or .orig files" >&2; exit 1
fi

# Device trees: the chip's includes (and trees), and the devices' trees.
DTSDIR="arch/arm64/boot/dts/$DTS_ARCH"
cp /dts/* "$DTSDIR/"
TREES=""
while read -r what a b; do
  case "$what" in
    device) cp /devices/"$a"/dts/"$PREFIX"*.dts "$DTSDIR/" ;;
    tree) TREES="$TREES $b" ;;
  esac
done < /out/plan.txt
# Panel tables (CONFIG_EXTRA_FIRMWARE_DIR=/build/firmware): the chip's firmware/ folder (tables of models with no
# device folder yet) and every device of the family with a firmware/ folder.
mkdir -p /build/firmware
while read -r what a _; do
  if [ "$what" = firmware ] && [ "$a" = chip ]; then cp -R /chip-kernel/firmware/. /build/firmware/
  elif [ "$what" = firmware ]; then cp -R /devices/"$a"/firmware/. /build/firmware/; fi
done < /out/plan.txt

# The config: the pinned file, resolved; it must not change.
export ARCH=arm64
MAKEARGS=(-j"$JOBS")
cp /pinned.config .config
make "${MAKEARGS[@]}" olddefconfig >/dev/null
cp .config /out/.config
if ! cmp -s /pinned.config .config; then
  diff -u /pinned.config .config > /out/config.diff || true
  echo "== the resolved config differs from the pinned one (config.diff)"
fi

echo "== building"
make "${MAKEARGS[@]}" Image modules
cp arch/arm64/boot/Image System.map /out/
make -s kernelrelease > /out/uname-r
make "${MAKEARGS[@]}" INSTALL_MOD_PATH=/build/modinst INSTALL_MOD_STRIP=1 modules_install >/dev/null
rm -f /build/modinst/lib/modules/*/build /build/modinst/lib/modules/*/source
find /build/modinst -exec touch -h -d "@$SOURCE_DATE_EPOCH" {} +
tar --sort=name --mtime="@$SOURCE_DATE_EPOCH" --owner=0 --group=0 --numeric-owner \
  -C /build/modinst -cf - lib | gzip -9n > /out/modules.tgz
(cd /build/modinst && find lib -name '*.ko' | sort) > /out/modules.list
# With TRIM_UNUSED_KSYMS the kernel exports only what these modules use: every module must still resolve every
# symbol against this kernel.
if grep -qx 'CONFIG_TRIM_UNUSED_KSYMS=y' .config; then
  depmod -b /build/modinst -e -F System.map "$(cat /out/uname-r)" 2> /out/depmod-check.txt || true
  if [ -s /out/depmod-check.txt ]; then cat /out/depmod-check.txt >&2; echo "depmod: unresolved symbols" >&2; exit 1; fi
  echo "depmod -e: every module's symbols resolve" > /out/depmod-check.txt
fi

# Where the built-in code is: each directory's built-in.a (text+data, no bss, decimal), largest first, and the
# kernel's sections.
find . -mindepth 2 -maxdepth 4 -name built-in.a | sort | while read -r a; do
  printf '%s %s\n' "$(size -t "$a" 2>/dev/null | tail -1 | awk '{print $1 + $2}')" "${a#./}"
done | sort -rn > /out/size-by-dir.txt || true
size -A vmlinux > /out/size-sections.txt 2>&1 || true

# The trees, each built and decompiled.
for t in $TREES; do
  make "${MAKEARGS[@]}" "$DTS_ARCH/$PREFIX$t.dtb"
  cp "$DTSDIR/$PREFIX$t.dtb" "/out/$t.dtb"
  dtc -q -I dtb -O dts -o "/out/$t.dts" "/out/$t.dtb"
done

# Compressed kernels for U-Boot: gzip, and LZ4 frame format (magic 04 22 4d 18; ulz4fn() needs independent blocks,
# lib/lz4_wrapper.c).
gzip -9 -n -c /out/Image > /out/Image.gz
lz4 -9 -q -c /out/Image > /out/Image.lz4
hdr="$(od -An -tx1 -N6 /out/Image.lz4 | tr -d ' \n')"
case "$hdr" in
  04224d18*) ;;
  *) echo "Image.lz4 is not an LZ4 frame: $hdr" >&2; exit 1 ;;
esac
if [ $(( 0x${hdr:8:2} & 0x20 )) = 0 ]; then echo "Image.lz4 has dependent blocks" >&2; exit 1; fi
gzip -t /out/Image.gz
lz4 -d -q -c /out/Image.lz4 | cmp - /out/Image
gzip -d -c /out/Image.gz | cmp - /out/Image

# Sizes, strings and tools for pins.json.
{
  echo "lz4_header $(od -An -tx1 -N7 /out/Image.lz4 | tr -d ' \n')"
  echo "gzip_version $(gzip --version | head -1)"
  echo "lz4_version $(lz4 --version 2>&1 | head -1)"
  echo "image_size $(stat -c %s /out/Image)"
  echo "image_lz4_9_size $(stat -c %s /out/Image.lz4)"
  echo "image_gzip9_size $(stat -c %s /out/Image.gz)"
  while read -r what _min text; do
    if [ "$what" = string ]; then echo "string_count $(grep -a -c -F "$text" /out/Image) $text"; fi
  done < /out/plan.txt
  v="$(cat /out/uname-r) SMP preempt pp1 mod_unload modversions aarch64"
  echo "string_count $(grep -a -c -F "$v" /out/Image) $v"
  for p in $(sed -n 's/^CONFIG_EXTRA_FIRMWARE="\(.*\)"$/\1/p' .config); do
    echo "string_count $(grep -a -c -F "$p" /out/Image) $p"
  done
  echo "logo_symbols $(grep -c ' logo_linux_clut224$' /out/System.map || true)"
  echo "uname_r $(cat /out/uname-r)"
  echo "initcalls $(grep -c ' __initcall__' /out/System.map)"
  echo "banner $(grep -a -o 'Linux version 7\.2\.0[^ ]* ([^)]*)[^%]*UTC 2026' /out/Image | head -1)"
  echo "gcc $(gcc --version | head -1)"
  echo "ld $(ld --version | head -1)"
  echo "make $(make --version | head -1)"
  echo "dtc $(dtc --version)"
  echo "modules $(wc -l < /out/modules.list)"
  echo "builtin y=$(grep -c '=y$' .config) m=$(grep -c '=m$' .config)"
  echo "elapsed_seconds $(( $(date +%s) - start ))"
} > /out/info.txt
cat /out/info.txt
INNER
  CURRENT=""
  local t
  for t in $(awk '$1 == "tree" {print $3}' "$PLAN"); do
    python3 -I "$ROOT/tools/kernel_recipe.py" dtb-report "$CHIP" "$out/$t.dtb" > "$out/dtb-check-$t.txt"
  done
}

ensure_image
build_one "$OUT_ROOT/$KERNEL" a
if [ -f "$OUT_ROOT/$KERNEL/config.diff" ]; then
  if [ "$UPDATE_CONFIG" = 1 ]; then
    cp "$OUT_ROOT/$KERNEL/.config" "$CONFIG"
    echo "== UPDATE_CONFIG=1: wrote the resolved config to ${CONFIG#$ROOT/}"
  else
    echo "$KERNEL: olddefconfig changed the pinned config ${CONFIG#$ROOT/} ($OUT_ROOT/$KERNEL/config.diff)" >&2
    exit 1
  fi
fi
[ "$REPRO" != 1 ] || build_one "$OUT_ROOT/repro/$KERNEL" b

# pins.json: inputs and outputs with their hashes, checked against the image builder's pins.
python3 -I "$ROOT/tools/kernel_recipe.py" record "$CHIP" "$KERNEL" "$OUT_ROOT" "$REPRO" "$IMAGE" \
  "$(docker image inspect --format '{{.Id}}' "$IMAGE")"
echo "== done: $OUT_ROOT/$KERNEL"
