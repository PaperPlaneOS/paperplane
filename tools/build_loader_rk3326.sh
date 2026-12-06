#!/bin/bash
# Build U-Boot proper from mainline U-Boot for the RK3326 devices (the A10 Mini V4 and the R36S) inside a throwaway
# arm64 Docker container, and pack it as the card's U-Boot slot image (uboot.img).
#
#   tools/build_loader_rk3326.sh              # every loader of the recipe, each built twice and compared
#   tools/build_loader_rk3326.sh m1           # one loader, built once
#   tools/build_loader_rk3326.sh check DIR    # the structure of a build's outputs, read as data
#
# The recipe is chips/rk3326/loader-mainline/loader.json: the U-Boot source pin (the H700 loader's), the defconfig,
# the files copied into the source (U-Boot's tree, its -u-boot.dtsi, the environment with the boot command), the
# patches (no fuzz) and the fragment (every line must reach the .config). Only U-Boot proper is built (make
# u-boot-dtb.bin); tools/rk_loaderimage.py packs it on the host at the recipe's slot load address. The rkbin DDR blob,
# miniloader and trust image are not built here: the image builder keeps U-Boot D's bytes for them.
#
# The source comes from the download cache (tools/fetch.py) and is built only inside the container (--rm, --network
# none, name pp-rk3326-loader-*); nothing else is touched. Build path, time, user, host, TZ and locale are fixed.
# Output: work/loader-build/rk3326/<loader>/ (OUT_ROOT): uboot.img, u-boot-dtb.bin, .config, u-boot.dtb, the ELF and
# map for analysis, logs; with REPRO=1 (the default for all loaders) a second build into <OUT_ROOT>/repro/ is
# compared and pins.json is written.
#
# Environment: JOBS (default 12), OUT_ROOT, REPRO, SRC_DIR (default work/src/loader-h700, the H700 builder's cache).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT_ROOT="${OUT_ROOT:-$ROOT/work/loader-build/rk3326}"
JOBS="${JOBS:-12}"
RECIPE_REL="chips/rk3326/loader-mainline/loader.json"

# check_build <dir>: uboot.img against u-boot-dtb.bin and the recipe's slot, and the .config's must-haves (python3
# -I, files read as data). Prints a report; fails on a bad one.
check_build() {
  python3 -I - "$ROOT" "$1" <<'PY'
import hashlib, importlib.util, json, os, sys
root, d = sys.argv[1:]
spec = importlib.util.spec_from_file_location("rk_loaderimage", os.path.join(root, "tools", "rk_loaderimage.py"))
rk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rk)
recipe = json.load(open(os.path.join(root, "chips/rk3326/loader-mainline/loader.json")))
slot = recipe["slot"]
bad, out = [], []
img = open(os.path.join(d, "uboot.img"), "rb").read()
payload = open(os.path.join(d, "u-boot-dtb.bin"), "rb").read()
try:
    heads = rk.info(img, slot["copy_kib"])
except rk.LoaderImageError as exc:
    heads = []
    bad.append(f"uboot.img: {exc}")
if heads:
    h = heads[0]
    out.append(f"slot copies {len(heads)} load {h['load']:#010x} size {h['size']} crc32 {h['crc32']:08x}")
    if len(heads) != slot["copies"] or len(img) != slot["copies"] * slot["copy_kib"] * 1024:
        bad.append("uboot.img is not the recipe's copies")
    if h["load"] != int(slot["load"], 16):
        bad.append(f"load {h['load']:#x}, the recipe says {slot['load']}")
    if rk.unpack(img, slot["copy_kib"])[:len(payload)] != payload:
        bad.append("uboot.img does not hold u-boot-dtb.bin")
    room = slot["copy_kib"] * 1024 - rk.HEADER_BYTES
    out.append(f"u-boot-dtb.bin {len(payload)} bytes of {room} ({len(payload) * 100 // room} %)")
cfg = {}
for line in open(os.path.join(d, ".config")):
    if line.startswith("CONFIG_") and "=" in line:
        k, v = line.rstrip("\n").split("=", 1)
        cfg[k] = v
want = {"CONFIG_TEXT_BASE": slot["load"], "CONFIG_ENV_IS_NOWHERE": "y", "CONFIG_BOOTDELAY": "0",
        "CONFIG_ROCKCHIP_RK8XX_DISABLE_BOOT_ON_POWERON": "y", "CONFIG_ROCKCHIP_PX30": "y"}
for k, v in want.items():
    ok = cfg.get(k, "").lower() == v.lower()
    out.append(f"config {k}={cfg.get(k)} {'ok' if ok else 'WANTED ' + v}")
    if not ok:
        bad.append(f"{k} is {cfg.get(k)}, wanted {v}")
for k in ("CONFIG_REGULATOR_PWM", "CONFIG_DM_REGULATOR_FIXED", "CONFIG_DEBUG_UART", "CONFIG_ENV_IS_IN_MMC",
          "CONFIG_DM_RNG", "CONFIG_EFI_LOADER", "CONFIG_BOOTSTD", "CONFIG_USB", "CONFIG_VIDEO"):
    if cfg.get(k) == "y":
        bad.append(f"{k} is on")
loader = recipe["loaders"].get(os.path.basename(os.path.normpath(d)))
if loader is None:
    bad.append(f"{d}: not a loader of the recipe")
else:
    has_optee = b"optee@8400000" in open(os.path.join(d, "u-boot.dtb"), "rb").read()
    out.append(f"trust {loader['trust']}: OP-TEE reservation in the tree {has_optee}")
    if has_optee != (loader["trust"] == "optee"):
        bad.append(f"the tree's OP-TEE reservation ({has_optee}) does not match trust {loader['trust']}")
banner = payload.find(b"U-Boot 2026.01")
if banner < 0:
    bad.append("no U-Boot 2026.01 banner in u-boot-dtb.bin")
else:
    out.append("banner " + payload[banner:payload.index(b"\0", banner)].decode("ascii", "replace"))
print("\n".join(out))
if bad:
    print("BAD: " + "; ".join(bad))
    sys.exit(1)
print("OK")
PY
}

if [ "${1:-}" = check ]; then
  check_build "$2"
  exit
fi

# recipe <query>: a value of the recipe (python3 -I, the JSON read as data).
#   loaders | loader_config <loader> | source <url|sha256|saved_as|unpacks_to> | defconfig | make_target | files
#   | series
recipe() {
  python3 -I - "$ROOT" "$RECIPE_REL" "$@" <<'PY'
import json, os, sys
root, rel, what, *args = sys.argv[1:]
r = json.load(open(os.path.join(root, rel)))
here = os.path.dirname(rel)
if what == "loaders":
    print(" ".join(r["loaders"]))
elif what == "loader_config":
    for line in r["loaders"][args[0]]["config"]:
        if not line.startswith("CONFIG_") or "\n" in line:
            sys.exit(f"{rel}: loaders.{args[0]}.config: {line!r} is not one CONFIG_ line")
        print(line)
elif what == "source":
    print(json.load(open(os.path.join(root, r["sources"]["u-boot"])))["source"][args[0]])
elif what in ("defconfig", "make_target"):
    print(r[what])
elif what == "files":
    for f in r["files"]:
        if not f["file"].startswith(here + "/") or ".." in f["file"].split("/") + f["to"].split("/"):
            sys.exit(f"{rel}: file {f['file']} -> {f['to']}: a file of {here}, to a path in the source")
        print(f["file"][len(here) + 1:] + " " + f["to"])
elif what == "series":
    folder = os.path.join(root, here, "patches")
    listed = [p["file"] for p in r["patches"]]
    have = sorted(os.listdir(folder))
    if listed != sorted(listed) or listed != have:
        sys.exit(f"{folder}: the recipe's patches {listed} are not the folder's {have} in number order")
    for name in have:
        if not open(os.path.join(folder, name), "rb").readline().startswith(b"Origin: "):
            sys.exit(f"{folder}/{name}: its first line is not Origin:")
    if r["fragment"] != os.path.join(here, "u-boot.fragment"):
        sys.exit(f"{rel}: fragment is {r['fragment']}")
    print("ok")
else:
    sys.exit(f"recipe: {what}?")
PY
}

recipe series >/dev/null
ALL_LOADERS="$(recipe loaders)"
WHAT="${1:-all}"
if [ "$WHAT" = all ]; then
  read -r -a LOADERS <<< "$ALL_LOADERS"; REPRO="${REPRO:-1}"
elif [[ " $ALL_LOADERS " == *" $WHAT "* ]]; then
  LOADERS=("$WHAT"); REPRO="${REPRO:-0}"
else
  echo "usage: $0 [all|${ALL_LOADERS// /|}|check DIR]" >&2; exit 2
fi

UBOOT_URL="$(recipe source url)"
UBOOT_SHA256="$(recipe source sha256)"
UBOOT_FILE="$(recipe source saved_as)"
UBOOT_DIR="$(recipe source unpacks_to)"
DEFCONFIG="$(recipe defconfig)"
MAKE_TARGET="$(recipe make_target)"
FILES_TEXT="$(recipe files)"
SLOT_LOAD="$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["slot"]["load"])' "$ROOT/$RECIPE_REL")"

# The build environment: the glibc SDK's loader set (sdk/glibc, Debian trixie, arm64), the H700 loader's.
BASE_IMAGE="$(python3 -I "$ROOT/tools/sdk.py" get glibc base_image)"
SNAPSHOT="$(python3 -I "$ROOT/tools/sdk.py" get glibc snapshot)"
IMAGE="$(python3 -I "$ROOT/tools/sdk.py" tag glibc loader)"
SOURCE_DATE_EPOCH=1794441600

SRC_DIR="${SRC_DIR:-$ROOT/work/src/loader-h700}"
mkdir -p "$SRC_DIR"
python3 -I "$ROOT/tools/fetch.py" get --url "$UBOOT_URL" --out "$SRC_DIR/$UBOOT_FILE" --sha256 "$UBOOT_SHA256"
python3 -I "$ROOT/tools/sdk.py" image glibc loader >/dev/null

CURRENT=""
cleanup() { [ -z "$CURRENT" ] || docker stop -t 0 "$CURRENT" >/dev/null 2>&1 || true; }
trap cleanup EXIT

# build_one <loader> <output dir> <run name>
build_one() {
  local loader="$1" out="$2" run="$3"
  rm -rf "$out"
  mkdir -p "$out"
  CURRENT="pp-rk3326-loader-$loader-$run-$$"
  echo "== $loader ($run): container $CURRENT, output $out"
  docker run --rm -i --name "$CURRENT" --pull=never --platform linux/arm64 --network none \
    -v "$SRC_DIR:/src:ro" -v "$ROOT/chips/rk3326/loader-mainline:/recipe:ro" -v "$out:/out" \
    -e JOBS="$JOBS" -e DEFCONFIG="$DEFCONFIG" -e MAKE_TARGET="$MAKE_TARGET" -e FILES_TEXT="$FILES_TEXT" \
    -e LOADER_CONFIG="$(recipe loader_config "$loader")" \
    -e UBOOT_FILE="$UBOOT_FILE" -e UBOOT_DIR="$UBOOT_DIR" \
    -e SOURCE_DATE_EPOCH="$SOURCE_DATE_EPOCH" -e LC_ALL=C.UTF-8 -e TZ=UTC \
    -e USER=paperplane -e HOSTNAME=docker \
    "$IMAGE" bash -s <<'INNER' 2>&1 | tee "$out/build.log"
set -euo pipefail
start=$(date +%s)
mkdir -p /build
cd /build
tar -xzf "/src/$UBOOT_FILE"
cd "/build/$UBOOT_DIR"
for p in /recipe/patches/*.patch; do
  echo "== applying $(basename "$p")"
  patch -p1 --fuzz=0 --no-backup-if-mismatch < "$p"
done
if find . -name '*.rej' -o -name '*.orig' | grep -q .; then
  echo "leftover .rej or .orig files" >&2; exit 1
fi
while read -r from to; do
  [ -n "$from" ] || continue
  [ ! -e "$to" ] || { echo "$to is already in the source" >&2; exit 1; }
  mkdir -p "$(dirname "$to")"
  cp "/recipe/$from" "$to"
  echo "== $from -> $to"
done <<< "$FILES_TEXT"

export CROSS_COMPILE=aarch64-linux-gnu- ARCH=arm LDFLAGS=""
make mrproper
make "$DEFCONFIG"
cp .config /out/config-defconfig
printf '%s\n' "$LOADER_CONFIG" > /build/loader.fragment
cp /build/loader.fragment /out/loader.fragment
scripts/kconfig/merge_config.sh -m -O . .config /recipe/u-boot.fragment /build/loader.fragment
make olddefconfig
cat /recipe/u-boot.fragment /build/loader.fragment | while IFS= read -r line; do
  case "$line" in
    CONFIG_*=*) grep -qxF "$line" .config || { echo "fragment line not taken: $line" >&2; exit 1; } ;;
    "# CONFIG_"*" is not set") sym="${line#\# }"; sym="${sym%% *}"
      if grep -q "^$sym=" .config; then echo "fragment line not taken: $line" >&2; exit 1; fi ;;
  esac
done
cp .config /out/.config
make -j"$JOBS" HOSTSTRIP=true "$MAKE_TARGET"

cp u-boot-dtb.bin u-boot u-boot.map /out/
cp dts/dt.dtb /out/u-boot.dtb
cmp -s dts/dt.dtb <(tail -c "$(stat -c %s dts/dt.dtb)" u-boot-dtb.bin) || { echo "u-boot-dtb.bin does not end with dt.dtb" >&2; exit 1; }
cp include/generated/env.txt /out/env.txt
diff -u /out/config-defconfig /out/.config > /out/config-vs-defconfig.diff || true
{
  echo "gcc $(aarch64-linux-gnu-gcc --version | head -1)"
  echo "ld $(aarch64-linux-gnu-ld --version | head -1)"
  echo "make $(make --version | head -1)"
  echo "dtc $(dtc --version)"
  echo "u_boot_dtb_bin_bytes $(stat -c %s u-boot-dtb.bin)"
  echo "uboot_banner $(strings -n 8 u-boot-dtb.bin | grep -m1 '^U-Boot 2026\.01')"
  echo "series $(cd /recipe/patches && ls *.patch | tr '\n' ' ')"
  echo "elapsed_seconds $(( $(date +%s) - start ))"
} > /out/info.txt
cat /out/info.txt
INNER
  CURRENT=""
  python3 -I "$ROOT/tools/rk_loaderimage.py" pack "$out/u-boot-dtb.bin" "$out/uboot.img" --load "$SLOT_LOAD" \
    | tee -a "$out/build.log"
  (cd "$out" && shasum -a 256 uboot.img u-boot-dtb.bin .config u-boot.dtb u-boot > sha256)
  check_build "$out" | tee "$out/check.txt"
}

mkdir -p "$OUT_ROOT"
for l in "${LOADERS[@]}"; do
  build_one "$l" "$OUT_ROOT/$l" a
done
if [ "$REPRO" = 1 ]; then
  for l in "${LOADERS[@]}"; do
    build_one "$l" "$OUT_ROOT/repro/$l" b
  done
fi

python3 -I - "$ROOT" "$OUT_ROOT" "$REPRO" "$BASE_IMAGE" "$SNAPSHOT" \
  "$(docker image inspect --format '{{.Id}}' "$IMAGE")" "$IMAGE" "$SOURCE_DATE_EPOCH" "${LOADERS[@]}" <<'PY'
import hashlib, json, os, sys
root, out, repro, base, snap, image_id, image_tag, epoch, *loaders = sys.argv[1:]

def sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()

def entry(path):
    return {"path": os.path.relpath(path, root), "sha256": sha(path), "size": os.path.getsize(path)}

compared = ("uboot.img", "u-boot-dtb.bin", ".config", "u-boot.dtb", "u-boot")
recipe = json.load(open(os.path.join(root, "chips/rk3326/loader-mainline/loader.json")))
pins = {
    "note": "Written by tools/build_loader_rk3326.sh. Built, never booted.",
    "container": {"base_image": base, "debian_snapshot": snap, "image_tag": image_tag,
                  "image_id": image_id, "platform": "linux/arm64"},
    "SOURCE_DATE_EPOCH": int(epoch),
    "loaders": {},
}
for name in loaders:
    d = os.path.join(out, name)
    info = dict(line.rstrip("\n").split(" ", 1) for line in open(os.path.join(d, "info.txt")) if " " in line)
    item = {n: entry(os.path.join(d, n)) for n in compared}
    item["info"] = info
    item["trust"] = recipe["loaders"][name]["trust"]
    if repro == "1":
        r = os.path.join(out, "repro", name)
        item["second_build_identical"] = {n: sha(os.path.join(d, n)) == sha(os.path.join(r, n)) for n in compared}
    pins["loaders"][name] = item
with open(os.path.join(out, "pins.json"), "w") as fh:
    json.dump(pins, fh, indent=2)
    fh.write("\n")
bad = [(n, f) for n, item in pins["loaders"].items()
       for f, ok in item.get("second_build_identical", {}).items() if not ok]
for n, item in pins["loaders"].items():
    print(n, item["uboot.img"]["sha256"], item["u-boot-dtb.bin"]["size"], item.get("second_build_identical"))
if bad:
    sys.exit("not reproduced: %s" % bad)
PY
echo "== done: $OUT_ROOT"
