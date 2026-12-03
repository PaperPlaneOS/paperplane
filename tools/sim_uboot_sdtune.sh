#!/bin/bash
# Runs boot.ini's SD tuning cache lines in a U-Boot sandbox on the host and checks what
# bootargs becomes for a missing, empty, short, longer, hostile and valid sdtune.bin.
#
#   tools/sim_uboot_sdtune.sh OUT_DIR [UPSTREAM_CHECKOUT]
#
# The Rockchip fork does not build as a sandbox, so the sandbox is upstream U-Boot v2017.09 (UPSTREAM_COMMIT), the
# release the fork is based on, with env_set_hex printing "0x%lx" as the fork's does; the code the lines run is the
# same in both. x86_64 matches arm64 here: little endian with an 8-byte ulong.
# UPSTREAM_CHECKOUT is a git repository that has the commit (default work/src/u-boot-upstream; git fetch --depth 1
# https://github.com/u-boot/u-boot.git refs/tags/v2017.09). Builds in a throwaway container (the uboot-legacy SDK's
# set u-boot) on tmpfs, without network. OUT_DIR gets one disk image per case, the logs and results.txt.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$(mkdir -p "$1" && cd "$1" && pwd)"
UPSTREAM="${2:-$ROOT/work/src/u-boot-upstream}"
UPSTREAM_COMMIT=abdf4d2a98fb450377c8b45c2aa4cee7f3b3b903  # v2017.09
IMAGE="$(python3 -I "$ROOT/tools/sdk.py" image uboot-legacy u-boot)"
CONTAINER="a10cfw-ubsim-$$"
python3 -I "$ROOT/tools/sim_uboot_sdtune_cases.py" "$OUT"
cleanup() { docker stop -t 0 "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker run -d --rm --name "$CONTAINER" --pull=never --platform linux/amd64 --network none \
  --tmpfs /build:rw,exec,size=2g -v "$OUT:/out" "$IMAGE" sleep 7200 >/dev/null
git -C "$UPSTREAM" archive --format=tar "$UPSTREAM_COMMIT" | docker exec -i "$CONTAINER" sh -c 'mkdir -p /build/u && tar -x -C /build/u --no-same-owner'
pin() { python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1]))["u_boot"]["source"][sys.argv[2]])' "$ROOT/chips/rk3326/chip.json" "$1"; }
FORK="${SRC_DIR:-$ROOT/work/src/u-boot-rk3326}/$(pin file)"
mkdir -p "$(dirname "$FORK")"
python3 -I "$ROOT/tools/fetch.py" get --tree "$(pin tree)" --sha256 "$(pin sha256)" --url "$(pin url)" --out "$FORK"
docker exec -i "$CONTAINER" sh -c 'mkdir -p /build/f && tar -xz -C /build/f --strip-components=1 --no-same-owner --wildcards "*/scripts/dtc/*"' < "$FORK"
docker exec -i "$CONTAINER" bash -e <<'INNER' 2>&1 | tee "$OUT/build.log" | tail -20
cd /build/f/scripts/dtc
for f in dtc-lexer.lex.c dtc-parser.tab.c dtc-parser.tab.h; do cp "${f}_shipped" "$f"; done
gcc -fcommon -O1 -I. -Ilibfdt -o /build/dtc checks.c data.c dtc.c flattree.c fstree.c \
  livetree.c srcpos.c treesource.c util.c dtc-lexer.lex.c dtc-parser.tab.c
cd /build/u
python3 - <<'PY'
p = "cmd/nvedit.c"
s = open(p).read()
old = 'int env_set_hex(const char *varname, ulong value)\n{\n\tchar str[17];\n\n\tsprintf(str, "%lx", value);'
new = 'int env_set_hex(const char *varname, ulong value)\n{\n\tchar str[19];\n\n\tsprintf(str, "0x%lx", value);'
assert s.count(old) == 1
open(p, "w").write(s.replace(old, new))
print("env_set_hex: 0x%lx, as the fork")
PY
make HOSTCC="gcc -fcommon" sandbox_defconfig >/dev/null
for o in CMD_SETEXPR REGEX HUSH_PARSER CMD_FAT FS_FAT CMD_FS_GENERIC CMD_MEMORY CMD_ECHO; do
  grep -q "^CONFIG_$o=y" .config || echo "MISSING CONFIG_$o"
done
make HOSTCC="gcc -fcommon" DTC=/build/dtc NO_SDL=1 KCFLAGS=-Wno-error -j10 >/dev/null 2>make.err || { grep -iE "error|undefined" make.err | head -40; exit 1; }
ls -la u-boot u-boot.dtb
INNER
docker exec -i "$CONTAINER" bash -e <<'INNER' | tee "$OUT/results.txt"
cd /build/u
for n in $(cat /out/cases.txt); do
  # The lines exactly as boot.ini has them, with the SD card (mmc 1:1) replaced by the
  # sandbox's host disk (host 0:1). Memory at the load address is first filled with 0xff,
  # as stale RAM. Then bootargs, printed between markers.
  sed "s/mmc 1:1/host 0:1/" /out/lines.txt >/build/run.txt
  printf 'echo "BOOTARGS<${bootargs}>"\n' >>/build/run.txt
  out=$(./u-boot -d u-boot.dtb -c "host bind 0 /out/$n.img; mw.l 0x01100000 0xffffffff 0x40; setenv bootargs \"root=/dev/mmcblk0p2 frontend=x\"
$(cat /build/run.txt)" 2>&1 || true)
  echo "CASE $n: $(printf '%s\n' "$out" | grep -o 'BOOTARGS<.*>' || echo 'NO BOOTARGS LINE')"
  printf '%s\n' "$out" | sed "s/^/  $n| /" >>/out/sandbox.log
done
INNER
python3 -I "$ROOT/tools/sim_uboot_sdtune_cases.py" "$OUT" --check
