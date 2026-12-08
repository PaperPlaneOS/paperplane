#!/bin/bash
# Runs the RK3326 mainline U-Boot's built-in boot command against a built image in a U-Boot sandbox on the host:
# the image (its MBR, BOOT and SYSTEM-A) is the sandbox's disk, the command is read from the image's U-Boot slot.
# Shows what the boot command does on the card up to the kernel start: the SD tuning cache from BOOT (none, then a
# valid sdtune.bin), the boot control record (zero in an image: slot 2, no trial), SYSTEM-A's /boot/extlinux/
# extlinux.conf read and parsed, the kernel and tree loaded, APPEND expanded, then the fallback when the first label
# returns (the sandbox cannot start an arm64 kernel, so every label returns, and BOOT's files are tried last).
# tests/integration/test_uboot_slots.py runs the trial and fallback cases on a disk of its own.
#
#   tools/sim_uboot_mainline_boot.sh IMAGE OUT_DIR
#
# IMAGE: an RK3326 image (every U-Boot variant has the same boot command). The sandbox is U-Boot proper from
# the same pinned source (chips/rk3326/loader-mainline/loader.json) with the ppslot patch (1111), sandbox_defconfig,
# built in a throwaway container (the glibc SDK's loader set, --network none). "mmc 0" becomes "host 0" (the
# sandbox's disk). OUT_DIR gets the console logs and results.txt. Nothing is written to IMAGE.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
IMG="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
OUT="$(mkdir -p "$2" && cd "$2" && pwd)"
RECIPE="$ROOT/chips/rk3326/loader-mainline/loader.json"
src() { python3 -I -c 'import json,sys; r=json.load(open(sys.argv[1])); print(json.load(open(sys.argv[2] + "/" + r["sources"]["u-boot"]))["source"][sys.argv[3]])' "$RECIPE" "$ROOT" "$1"; }
UBOOT_FILE="$(src saved_as)"; UBOOT_DIR="$(src unpacks_to)"
SRC_DIR="${SRC_DIR:-$ROOT/work/src/loader-h700}"
python3 -I "$ROOT/tools/fetch.py" get --url "$(src url)" --out "$SRC_DIR/$UBOOT_FILE" --sha256 "$(src sha256)"
IMAGE="$(python3 -I "$ROOT/tools/sdk.py" image glibc loader)"

# The boot command from the slot's first copy, and two disks made of the whole image (MBR, BOOT and SYSTEM-A's file
# system): one as built, one with a valid sdtune.bin (magic 'PPSD', phase 120, 50 MHz, a CID) added with mtools.
python3 -I - "$ROOT" "$IMG" "$OUT" <<'PY'
import os, struct, sys
root, img, out = sys.argv[1:]
sys.path.insert(0, root)
from image.boot import rockchip
with open(img, "rb") as fh:
    fh.seek(rockchip.UBOOT_SLOT_SECTOR * 512)
    slot = fh.read(rockchip.UBOOT_SLOT_SECTORS * 512)
    fh.seek(0)
    head = fh.read()
cmd = rockchip.boot_command(slot)
with open(os.path.join(out, "pp_boot.txt"), "w") as fh:
    fh.write(cmd + "\n")
sim = cmd.replace("mmc 0", "host 0")
if sim.count("host 0:1") != 3 or "ppslot select host 0;" not in sim or sim.count("host 0:${pp_slot}") != 4:
    sys.exit("boot command: expected the SD tuning cache and two files on BOOT (mmc 0:1), ppslot select mmc 0 and "
             "four sysboots of mmc 0:${pp_slot}")
with open(os.path.join(out, "pp_boot.sim"), "w") as fh:
    fh.write(sim)
with open(os.path.join(out, "env.txt"), "w") as fh:
    fh.write("pp_boot=" + sim + "\n")
for name in ("disk-plain.img", "disk-sdtune.img"):
    with open(os.path.join(out, name), "wb") as fh:
        fh.write(head)
rec = struct.pack("<IHH", 0x44535050, 120, 50) + struct.pack("<4I", 0x03534453, 0x47343847, 0x80a1b2c3, 0x0d0e0f10)
with open(os.path.join(out, "sdtune.bin"), "wb") as fh:
    fh.write(rec)
print("sdtune", rec.hex())
PY
P1_OFFSET=$((32768 * 512))
printf 'drive s: file="%s" offset=%d\nmtools_skip_check=1\n' "$OUT/disk-sdtune.img" "$P1_OFFSET" > "$OUT/mtoolsrc"
MTOOLSRC="$OUT/mtoolsrc" mcopy -o "$OUT/sdtune.bin" s:/sdtune.bin

CONTAINER="pp-rk3326-ubsim-$$"
cleanup() { docker stop -t 0 "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker run --rm -i --name "$CONTAINER" --pull=never --platform linux/arm64 --network none \
  --tmpfs /build:rw,exec,size=3g -v "$SRC_DIR:/src:ro" -v "$OUT:/out" \
  -v "$ROOT/chips/rk3326/loader-mainline/patches:/patches:ro" \
  -e UBOOT_FILE="$UBOOT_FILE" -e UBOOT_DIR="$UBOOT_DIR" -e LC_ALL=C.UTF-8 -e TZ=UTC \
  "$IMAGE" bash -s <<'INNER' 2>&1 | tee "$OUT/build.log" | tail -5
set -euo pipefail
cd /build
tar -xzf "/src/$UBOOT_FILE"
cd "$UBOOT_DIR"
patch -p1 -F0 --quiet < /patches/1111-ppslot-boot-control-command.patch
make sandbox_defconfig >/dev/null
scripts/config -d CONFIG_SDL -d CONFIG_CMD_UPL -d CONFIG_UNIT_TEST -d CONFIG_LTO -d CONFIG_EFI_LOADER -d CONFIG_EFI_CAPSULE_AUTHENTICATE -e CONFIG_CMD_SYSBOOT -e CONFIG_CMD_SETEXPR -e CONFIG_LZ4 -e CONFIG_LEGACY_IMAGE_FORMAT -e CONFIG_CMD_PPSLOT -e CONFIG_FS_EXT4
make olddefconfig >/dev/null
make NO_SDL=1 -j12 u-boot u-boot.dtb >/dev/null 2>/build/make.err || { tail -40 /build/make.err; exit 1; }
for d in plain sdtune; do
  # The boot command as U-Boot runs bootcmd: imported into the environment as text (env import -t, so nothing is
  # quoted or expanded on the way), then run.
  ./u-boot -d u-boot.dtb -c "host bind 0 /out/disk-$d.img; load hostfs - 0x1000000 /out/env.txt; \
    env import -t 0x1000000 \${filesize}; printenv pp_boot; run pp_boot; printenv pp_sdtune; printenv pp_slot; \
    printenv pp_bc; printenv bootargs; \
    echo SIM_END" > "/out/console-$d.txt" 2>&1 || true
done
INNER
{
  for d in plain sdtune; do
    f="$OUT/console-$d.txt"
    echo "== $d"
    grep -E "^append: |Retrieving file|Unsupported|SIM_END|pp_sdtune=|pp_slot=|pp_bc=|Bad |Unknown command|syntax error|Skipping" "$f" || true
  done
} | tee "$OUT/results.txt"
