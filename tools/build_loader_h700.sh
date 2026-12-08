#!/bin/bash
# Build the Anbernic H700 boot loader (every H700 device's: LPDDR3 or LPDDR4, the type read from the board's strap at
# boot) inside a throwaway arm64 Docker container, with ROCKNIX's recipe (ROCKNIX/distribution 182cb1a618d4).
#
#   tools/build_loader_h700.sh              # the loader (m3h), built twice and compared
#   tools/build_loader_h700.sh m3h          # built once
#   tools/build_loader_h700.sh check FILE [CONFIG]
#                                          # structure check of any loader file, as data
#
# The recipe is chips/h700/loader/loader.json, with the sources and patches in packages/u-boot-sunxi and
# packages/tf-a: U-Boot with ROCKNIX's patches and defconfigs, TF-A's BL31 with the h700-suspend-stub (MagnominusGit)
# for both memory types, then the chip's own patches and u-boot.fragment. All patches apply with no fuzz. check
# compares the built .config with both memory types' values (ROCKNIX's LPDDR4 defconfig as the base, its LPDDR3
# defconfig's as the strap's LPDDR3 set), each type with its own DCDC3 value.
#
# Sources come from the download cache (tools/fetch.py) and are built only inside the container (--rm, --network
# none, name pp-h700-loader-*); nothing else is touched. Build path, time, user, host, TZ and locale are fixed.
# Output: work/loader-build/h700/<loader>/ (OUT_ROOT): u-boot-sunxi-with-spl.bin, .config, logs and files for
# analysis; with REPRO=1 (the default for both) a second build into <OUT_ROOT>/repro/ is compared and pins.json is
# written.
#
# Environment: JOBS (default 12), OUT_ROOT, REPRO, SRC_DIR (default work/src/loader-h700).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT_ROOT="${OUT_ROOT:-$ROOT/work/loader-build/h700}"
JOBS="${JOBS:-12}"

# check_loader <file> [<config>]: the loader's structure, read as data (python3 -I, the
# file's path as an argument, nothing executed). Prints a report; fails on a bad header.
check_loader() {
  python3 -I - "$@" <<'PY'
import hashlib, struct, sys

path = sys.argv[1]
config = sys.argv[2] if len(sys.argv) > 2 else None
data = open(path, "rb").read()
out = []
def say(*a):
    out.append(" ".join(str(x) for x in a))
bad = []

# Loader length: up to the last byte that is not 0x00 or 0xff (the rule of tools/rocknix_loader_extract.py).
end = len(data)
while end and data[end - 1] in (0, 0xff):
    end -= 1
say("file", path)
say("file_bytes", len(data), "loader_length_rule_bytes", end, "sha256", hashlib.sha256(data).hexdigest())
say("loader_length_sha256", hashlib.sha256(data[:end]).hexdigest())
limit = (32768 - 16) * 512
say("room_before_sector_32768", limit, "fits", len(data) <= limit)
if len(data) > limit:
    bad.append("larger than sectors 16-32767")

# eGON header (include/sunxi_image.h struct boot_file_head; checksum rule as in
# tools/sunxi_egon.c: 32-bit sum of the first `length` bytes with the checksum field
# holding BROM_STAMP_VALUE 0x5f0a6c39).
magic = data[4:12]
csum, length = struct.unpack_from("<II", data, 12)
say("egon_magic", magic, "length", length, "stored_checksum", hex(csum))
if magic != b"eGON.BT0":
    bad.append("no eGON.BT0 at byte 4")
elif length % 4 or length > len(data) or length == 0:
    bad.append("bad eGON length")
else:
    words = list(struct.unpack_from("<%dI" % (length // 4), data, 0))
    words[3] = 0x5F0A6C39
    calc = sum(words) & 0xFFFFFFFF
    say("egon_checksum_computed", hex(calc), "valid", calc == csum)
    if calc != csum:
        bad.append("eGON checksum wrong")
    spl_sig = data[20:24]
    say("spl_signature", spl_sig)

# FIT: the first flattened device tree after the SPL.
def find_fdt(start):
    i = start
    while True:
        i = data.find(b"\xd0\x0d\xfe\xed", i)
        if i < 0:
            return -1
        total = struct.unpack_from(">I", data, i + 4)[0]
        if 0x40 <= total <= len(data) - i:
            return i
        i += 4

def parse_fdt(base):
    (magic, total, off_struct, off_strings, off_rsv, version, _lcv, _boot, size_strings,
     size_struct) = struct.unpack_from(">10I", data, base)
    strings = data[base + off_strings: base + off_strings + size_strings]
    p = base + off_struct
    nodes, stack = [], []
    while True:
        tag = struct.unpack_from(">I", data, p)[0]
        p += 4
        if tag == 1:
            e = data.index(b"\0", p)
            name = data[p:e].decode("ascii", "replace")
            p = (e + 4) & ~3
            stack.append(name)
            nodes.append(("/".join(stack) or "/", {}))
        elif tag == 2:
            stack.pop()
        elif tag == 3:
            ln, nameoff = struct.unpack_from(">II", data, p)
            p += 8
            val = data[p:p + ln]
            p = (p + ln + 3) & ~3
            pname = strings[nameoff:strings.index(b"\0", nameoff)].decode()
            nodes[-1][1][pname] = val
        elif tag == 4:
            continue
        elif tag == 9:
            break
        else:
            raise ValueError("bad FDT tag %d" % tag)
    return total, nodes

if not bad:
    fit = find_fdt(length)
    say("fit_offset", fit)
    if fit < 0:
        bad.append("no FIT after the SPL")
    else:
        total, nodes = parse_fdt(fit)
        say("fit_totalsize", total)
        def text(v):
            return v.rstrip(b"\0").decode("ascii", "replace").replace("\0", ",")
        def num(v):
            return "0x%x" % struct.unpack(">I", v)[0] if len(v) == 4 else ("0x%x" % struct.unpack(">Q", v)[0] if len(v) == 8 else v.hex())
        images = {}
        for name, props in nodes:
            parts = name.split("/")
            if len(parts) == 3 and parts[1] == "images":
                images[parts[2]] = props
            if name.endswith("configurations") or (len(parts) == 3 and parts[1] == "configurations"):
                say("fit_node", name, " ".join("%s=%s" % (k, text(v)) for k, v in props.items()))
        for name, props in images.items():
            fields = []
            for k in ("description", "type", "os", "arch", "compression"):
                if k in props:
                    fields.append("%s=%s" % (k, text(props[k])))
            for k in ("load", "entry", "data-offset", "data-size", "data-position"):
                if k in props:
                    fields.append("%s=%s" % (k, num(props[k])))
            say("fit_image", name, " ".join(fields))
            blob = None
            if "data" in props:
                blob = props["data"]
            elif "data-offset" in props and "data-size" in props:
                off = fit + ((total + 3) & ~3) + struct.unpack(">I", props["data-offset"])[0]
                size = struct.unpack(">I", props["data-size"])[0]
                blob = data[off:off + size]
                # External data: SPL reads it in 512-byte blocks straight to the
                # load address only if it starts on a block of the card (the loader sits at
                # byte 8192, a block boundary).
                say("fit_image_external", name, "file_offset", off, "card_byte", 8192 + off,
                    "block_aligned", (8192 + off) % 512 == 0, "end_before_file_end", off + size <= len(data))
                if (8192 + off) % 512 or off + size > len(data):
                    bad.append("FIT image %s data not on a 512-byte block or past the file" % name)
            if blob is not None:
                say("fit_image_sha256", name, hashlib.sha256(blob).hexdigest(), "bytes", len(blob))
                if name == "uboot":
                    i = blob.find(b"U-Boot 20")
                    if i >= 0:
                        say("uboot_version_string", blob[i:blob.index(b"\0", i)].decode("ascii", "replace"))
                if name == "atf":
                    for marker in (b"v2.12", b"Built :"):
                        j = blob.find(marker)
                        if j >= 0:
                            k = blob.find(b"\0", j)
                            say("bl31_string", blob[max(0, j - 16):k].replace(b"\0", b" ").decode("ascii", "replace"))
        atf = images.get("atf", {})
        if atf.get("load") != struct.pack(">I", 0x40000000) or atf.get("entry") != struct.pack(">I", 0x40000000):
            bad.append("FIT atf load/entry is not 0x40000000")
        if "uboot" not in images:
            bad.append("FIT has no uboot image")
# SPL strings (version banner).
i = data.find(b"U-Boot SPL 20")
if 0 <= i < length:
    say("spl_version_string", data[i:data.index(b"\0", i)].decode("ascii", "replace"))

if config:
    # LPDDR4: ROCKNIX's anbernic_rg35xx_h700_lpddr4_defconfig, the same as mainline U-Boot's
    # configs/anbernic_rg35xx_h700_defconfig and the stock RG34XX boot0 header in clock, ODT, DRI, ODT_EN, TPR2 and
    # TPR10; DCDC3 1100 mV. TPR6/11/12: ROCKNIX's and mainline's.
    want = {
        "CONFIG_SUNXI_DRAM_H616_LPDDR4": "y", "CONFIG_DRAM_CLK": "672",
        "CONFIG_AXP_DCDC2_VOLT": "940", "CONFIG_AXP_DCDC3_VOLT": "1100",
        "CONFIG_DRAM_SUNXI_DX_ODT": "0x08080808", "CONFIG_DRAM_SUNXI_DX_DRI": "0x0e0e0e0e",
        "CONFIG_DRAM_SUNXI_CA_DRI": "0x0e0e", "CONFIG_DRAM_SUNXI_ODT_EN": "0x7887bbbb",
        "CONFIG_DRAM_SUNXI_TPR2": "0x1", "CONFIG_DRAM_SUNXI_TPR6": "0x40808080",
        "CONFIG_DRAM_SUNXI_TPR10": "0x402f6633", "CONFIG_DRAM_SUNXI_TPR11": "0x1b1f1e1c",
        "CONFIG_DRAM_SUNXI_TPR12": "0x06060606", "CONFIG_DRAM_SUNXI_PHY_ADDR_MAP_1": "y",
        "CONFIG_MACH_SUN50I_H616": "y", "CONFIG_BOOTDELAY": "0",
    }
    # LPDDR3, when the strap selects it (patch 2013): ROCKNIX's anbernic_rg35xx_h700_lpddr3_defconfig key for key
    # (its clock and TPR2 are LPDDR4's), DCDC3 1200 mV; the boards' sizes, 512 MiB to 2 GiB.
    want.update({
        "CONFIG_SUNXI_DRAM_H616_STRAP": "y",
        "CONFIG_SUNXI_DRAM_STRAP_LPDDR3_DX_ODT": "0x06060606", "CONFIG_SUNXI_DRAM_STRAP_LPDDR3_DX_DRI": "0x0d0d0d0d",
        "CONFIG_SUNXI_DRAM_STRAP_LPDDR3_CA_DRI": "0x1919", "CONFIG_SUNXI_DRAM_STRAP_LPDDR3_ODT_EN": "0x9988eeee",
        "CONFIG_SUNXI_DRAM_STRAP_LPDDR3_TPR6": "0x2fb08080", "CONFIG_SUNXI_DRAM_STRAP_LPDDR3_TPR10": "0x402f4489",
        "CONFIG_SUNXI_DRAM_STRAP_LPDDR3_TPR11": "0x10121013", "CONFIG_SUNXI_DRAM_STRAP_LPDDR3_TPR12": "0x0d0e0d0e",
        "CONFIG_SUNXI_DRAM_STRAP_LPDDR3_DCDC3_VOLT": "1200",
        "CONFIG_SUNXI_DRAM_STRAP_MIN_SIZE_MB": "512", "CONFIG_SUNXI_DRAM_STRAP_MAX_SIZE_MB": "2048",
    })
    have = {}
    for line in open(config):
        if line.startswith("CONFIG_") and "=" in line:
            k, v = line.rstrip("\n").split("=", 1)
            have[k] = v
    for k, v in want.items():
        ok = have.get(k) == v
        say("config", k, have.get(k), "rocknix", v, "same" if ok else "DIFFERENT")
        if not ok:
            bad.append("config %s is %s, wanted %s" % (k, have.get(k), v))
    if have.get("CONFIG_SUNXI_DRAM_H616_LPDDR3") == "y":
        bad.append("config CONFIG_SUNXI_DRAM_H616_LPDDR3=y: LPDDR3 is the strap's set, not the build's type")
    # A failed training panics, and only a panic that resets (no PANIC_HANG, no SPL SYSRESET: arch/arm/lib/reset.c's
    # reset_misc) reaches the power-off.
    for k in ("CONFIG_PANIC_HANG", "CONFIG_SPL_SYSRESET"):
        if have.get(k) == "y":
            bad.append("config %s=y: a failed training would not power off" % k)
    for k in ("CONFIG_SUNXI_DRAM_H616_LPDDR4", "CONFIG_SUNXI_DRAM_H616_LPDDR3", "CONFIG_SUNXI_DRAM_H616_DDR3_1333",
              "CONFIG_AXP_DCDC1_VOLT"):
        say("config", k, have.get(k, "(not set)"))
print("\n".join(out))
if bad:
    print("BAD: " + "; ".join(bad))
    sys.exit(1)
print("OK")
PY
}

if [ "${1:-}" = check ]; then
  shift
  check_loader "$@"
  exit
fi

RECIPE="$ROOT/chips/h700/loader/loader.json"
# recipe <query>: a value of the recipe (python3 -I, the JSON read as data).
#   loaders | loader <name> defconfig | source <u-boot|tf-a|suspend-stub> <url|sha256|saved_as|unpacks_to>
#   | tf_a_args | fit_align | series
recipe() {
  python3 -I - "$ROOT" "$@" <<'PY'
import json, os, sys
root, what, *args = sys.argv[1:]
r = json.load(open(os.path.join(root, "chips/h700/loader/loader.json")))
def src(name):
    s = r["sources"][name]
    return json.load(open(os.path.join(root, s)))["source"] if isinstance(s, str) else s
if what == "loaders":
    print(" ".join(r["loaders"]))
elif what == "loader":
    print(r["loaders"][args[0]][args[1]])
elif what == "source":
    print(src(args[0])[args[1]])
elif what == "tf_a_args":
    print("\n".join(r["tf_a_make_args"]))
elif what == "fit_align":
    print(r["fit_align"])
elif what == "series":
    for pkg, d in (("packages/u-boot-sunxi/package.json", "packages/u-boot-sunxi/patches"),
                   ("packages/tf-a/package.json", "packages/tf-a/patches"), (None, "chips/h700/loader/patches")):
        listed = [p["file"] for p in (json.load(open(os.path.join(root, pkg))) if pkg else r)["patches"]]
        have = sorted(os.listdir(os.path.join(root, d)))
        if listed != sorted(listed) or listed != have:
            sys.exit(f"{d}: the recipe's patches {listed} are not the folder's {have} in number order")
        for name in have:
            if not open(os.path.join(root, d, name), "rb").readline().startswith(b"Origin: "):
                sys.exit(f"{d}/{name}: its first line is not Origin:")
    print("ok")
else:
    sys.exit(f"recipe: {what}?")
PY
}

recipe series >/dev/null
ALL_LOADERS="$(recipe loaders)"
WHAT="${1:-all}"
if [ "$WHAT" = all ]; then
  read -r -a VARIANTS <<< "$ALL_LOADERS"; REPRO="${REPRO:-1}"
elif [[ " $ALL_LOADERS " == *" $WHAT "* ]]; then
  VARIANTS=("$WHAT"); REPRO="${REPRO:-0}"
else
  echo "usage: $0 [all|${ALL_LOADERS// /|}|check FILE [CONFIG]]" >&2; exit 2
fi

# Pins: the recipe's (ROCKNIX's for U-Boot, TF-A and the stub).
UBOOT_URL="$(recipe source u-boot url)"
UBOOT_SHA256="$(recipe source u-boot sha256)"
UBOOT_FILE="$(recipe source u-boot saved_as)"
UBOOT_DIR="$(recipe source u-boot unpacks_to)"
TFA_URL="$(recipe source tf-a url)"
TFA_SHA256="$(recipe source tf-a sha256)"
TFA_FILE="$(recipe source tf-a saved_as)"
TFA_DIR="$(recipe source tf-a unpacks_to)"
STUB_URL="$(recipe source suspend-stub url)"
STUB_SHA256="$(recipe source suspend-stub sha256)"
STUB_FILE="$(recipe source suspend-stub saved_as)"
STUB_DIR="$(recipe source suspend-stub unpacks_to)"
TFA_ARGS_TEXT="$(recipe tf_a_args)"
FIT_ALIGN="$(recipe fit_align)"

# The build environment: the glibc SDK with the loader's build packages (sdk/glibc, set loader: Debian trixie, arm64,
# packages at one snapshot date), made offline from the download cache by tools/sdk.py when missing. The base image
# and the snapshot go into the record.
BASE_IMAGE="$(python3 -I "$ROOT/tools/sdk.py" get glibc base_image)"
SNAPSHOT="$(python3 -I "$ROOT/tools/sdk.py" get glibc snapshot)"
IMAGE="$(python3 -I "$ROOT/tools/sdk.py" tag glibc loader)"
SOURCE_DATE_EPOCH=1794441600

SRC_DIR="${SRC_DIR:-$ROOT/work/src/loader-h700}"

sha256() { shasum -a 256 "$1" | cut -d' ' -f1; }

# fetch <url> <file in SRC_DIR> <sha256>: from the download cache (tools/fetch.py: PP_DL; the network only for a
# file the cache lacks, never with PP_OFFLINE=1).
fetch() {
  mkdir -p "$SRC_DIR"
  python3 -I "$ROOT/tools/fetch.py" get --url "$1" --out "$SRC_DIR/$2" --sha256 "$3"
}
fetch "$UBOOT_URL" "$UBOOT_FILE" "$UBOOT_SHA256"
fetch "$TFA_URL" "$TFA_FILE" "$TFA_SHA256"
fetch "$STUB_URL" "$STUB_FILE" "$STUB_SHA256"

ensure_image() { python3 -I "$ROOT/tools/sdk.py" image glibc loader >/dev/null; }

CURRENT=""
cleanup() { [ -z "$CURRENT" ] || docker stop -t 0 "$CURRENT" >/dev/null 2>&1 || true; }
trap cleanup EXIT

# build_one <loader> <output dir> <run name>
build_one() {
  local variant="$1" out="$2" run="$3"
  rm -rf "$out"
  mkdir -p "$out"
  CURRENT="pp-h700-loader-$variant-$run-$$"
  echo "== $variant ($run): container $CURRENT, output $out"
  docker run --rm -i --name "$CURRENT" --pull=never --platform linux/arm64 --network none \
    -v "$SRC_DIR:/src:ro" -v "$ROOT/packages/u-boot-sunxi/patches:/u-boot:ro" \
    -v "$ROOT/packages/u-boot-sunxi/configs:/u-boot-configs:ro" -v "$ROOT/packages/tf-a/patches:/tf-a:ro" \
    -v "$ROOT/chips/h700/loader/patches:/chip:ro" -v "$ROOT/chips/h700/loader/u-boot.fragment:/u-boot.fragment:ro" \
    -v "$out:/out" \
    -e VARIANT="$variant" -e JOBS="$JOBS" -e DEFCONFIG="$(recipe loader "$variant" defconfig)" \
    -e TFA_ARGS_TEXT="$TFA_ARGS_TEXT" -e FIT_ALIGN="$FIT_ALIGN" \
    -e UBOOT_FILE="$UBOOT_FILE" -e UBOOT_DIR="$UBOOT_DIR" -e TFA_FILE="$TFA_FILE" \
    -e TFA_DIR="$TFA_DIR" -e STUB_FILE="$STUB_FILE" -e STUB_DIR="$STUB_DIR" \
    -e SOURCE_DATE_EPOCH="$SOURCE_DATE_EPOCH" -e LC_ALL=C.UTF-8 -e TZ=UTC \
    -e USER=paperplane -e HOSTNAME=docker \
    "$IMAGE" bash -s <<'INNER' 2>&1 | tee "$out/build.log"
set -euo pipefail
start=$(date +%s)
CROSS=aarch64-linux-gnu-
mkdir -p /build
cd /build
tar -xzf "/src/$UBOOT_FILE"
tar -xzf "/src/$TFA_FILE"
tar -xzf "/src/$STUB_FILE"

apply() {  # apply <tree> <patch>: no fuzz, nothing left behind
  echo "== applying $(basename "$2") to $1"
  patch -d "$1" -p1 --fuzz=0 --no-backup-if-mismatch < "$2"
}

# U-Boot: ROCKNIX's sources/ (the defconfigs) and patches, in number order.
cp /u-boot-configs/*_defconfig "$UBOOT_DIR/configs/"
for p in /u-boot/*.patch; do apply "$UBOOT_DIR" "$p"; done
for p in /tf-a/*.patch; do apply "$TFA_DIR" "$p"; done
if find "$UBOOT_DIR" "$TFA_DIR" -name '*.rej' -o -name '*.orig' | grep -q .; then
  echo "leftover .rej or .orig files" >&2; exit 1
fi

# Suspend stubs, as ROCKNIX's h700-suspend-stub package builds them: one per memory type,
# from the patched U-Boot tree's DRAM driver and the TF-A tree's parameter header.
STUB=/build/$STUB_DIR
: > /build/stub-keys
for v in lpddr4 lpddr3; do
  mkdir -p "/build/stub-$v"
  make -C "/build/stub-$v" -f "$STUB/Makefile" SRC_DIR="$STUB" UBOOT_DIR="/build/$UBOOT_DIR" \
    ATF_DIR="/build/$TFA_DIR" DEFCONFIG="/build/$UBOOT_DIR/configs/anbernic_rg35xx_h700_${v}_defconfig" \
    OUT="suspend_stub_$v.bin" CROSS_COMPILE="$CROSS"
  key="$(awk '$2 == "STUB_DRAM_TYPE" || $2 == "CONFIG_DRAM_CLK" { printf "%s ", $3 }' "/build/stub-$v/boards/board.h")"
  if grep -qx "$key" /build/stub-keys; then echo "stub $v has the same DRAM type/clock as another" >&2; exit 1; fi
  echo "$key" >> /build/stub-keys
  echo "== stub $v: DRAM type/clock $key"
  cp "/build/stub-$v/boards/board.h" "/out/stub-$v-board.h"
done

# TF-A BL31 (ROCKNIX: CFLAGS and LDFLAGS empty in the environment, release build). CC is
# the target gcc in ROCKNIX's build environment; ROCKNIX's 000 patch assembles with $(CC),
# and TF-A drops make's default CC (make_helpers/toolchain.mk:34-35), so it is set here.
# The recipe's tf_a_make_args add words to the make command line.
TFA_ARGS=()
while IFS= read -r w; do [ -z "$w" ] || TFA_ARGS+=("$w"); done <<< "$TFA_ARGS_TEXT"
echo "== TF-A extra make words: ${TFA_ARGS[*]:-(none)}"
( cd "/build/$TFA_DIR" && CC="${CROSS}gcc" CROSS_COMPILE="$CROSS" LDFLAGS="" CFLAGS="" make -j"$JOBS" PLAT=sun50i_h616 \
    SUNXI_SYSTEM_SUSPEND=1 SUNXI_SUSPEND_STUB="$STUB/suspend_stub_lpddr4.bin" \
    SUNXI_SUSPEND_STUB2="$STUB/suspend_stub_lpddr3.bin" ${TFA_ARGS[@]+"${TFA_ARGS[@]}"} bl31 )
cp "/build/$TFA_DIR/build/sun50i_h616/release/bl31.bin" /build/bl31.bin
cp "/build/$TFA_DIR/build/sun50i_h616/release/bl31/bl31.elf" /out/bl31.elf  # analysis only

# The chip's series goes in only now, so the stubs do not depend on it.
for p in /chip/*.patch; do apply "$UBOOT_DIR" "$p"; done
FRAGMENTS=(/u-boot.fragment)
if find "$UBOOT_DIR" -name '*.rej' -o -name '*.orig' | grep -q .; then
  echo "leftover .rej or .orig files" >&2; exit 1
fi

cd "/build/$UBOOT_DIR"
export CROSS_COMPILE="$CROSS" ARCH=arm LDFLAGS=""
make mrproper
make "$DEFCONFIG"
cp .config /out/config-defconfig
if [ "${#FRAGMENTS[@]}" -gt 0 ]; then
  scripts/kconfig/merge_config.sh -m -O . .config "${FRAGMENTS[@]}"
  make olddefconfig
  for frag in "${FRAGMENTS[@]}"; do
    while IFS= read -r line; do
      case "$line" in
        CONFIG_*=*) grep -qxF "$line" .config || { echo "fragment line not taken: $line ($frag)" >&2; exit 1; } ;;
        "# CONFIG_"*" is not set") sym="${line#\# }"; sym="${sym%% *}"
          if grep -q "^$sym=" .config; then echo "fragment line not taken: $line ($frag)" >&2; exit 1; fi ;;
      esac
    done < "$frag"
  done
fi
cp .config /out/.config
make -j"$JOBS" BL31=/build/bl31.bin HOSTSTRIP=true CONFIG_MKIMAGE_DTC_PATH="scripts/dtc/dtc"

# The recipe's fit_align: the FIT is made again by binman with external data, from a copy
# of u-boot.dtb whose binman node says so (u-boot.dtb itself is not changed), so SPL
# reads each image to its load address with no copy (common/spl/spl_fit.c).
if [ -n "$FIT_ALIGN" ]; then
  echo "== FIT with external data, aligned to $FIT_ALIGN"
  sha256sum u-boot.dtb > /build/u-boot.dtb.sha256
  cp u-boot.dtb pp-binman.dtb
  fdtput -t x pp-binman.dtb /binman/u-boot-sunxi-with-spl/fit fit,external-offset 0
  fdtput -t x pp-binman.dtb /binman/u-boot-sunxi-with-spl/fit fit,align "$FIT_ALIGN"
  make -j"$JOBS" BL31=/build/bl31.bin HOSTSTRIP=true CONFIG_MKIMAGE_DTC_PATH="scripts/dtc/dtc" \
    CONFIG_BINMAN_DTB=./pp-binman.dtb
  sha256sum -c /build/u-boot.dtb.sha256
fi

cp u-boot-sunxi-with-spl.bin spl/sunxi-spl.bin u-boot.dtb u-boot u-boot.map /out/
# For the host test of the LZ4 code and the flags it was built with (analysis only).
mkdir -p /out/obj
cp lib/lz4_wrapper.o lib/string.o lib/.lz4_wrapper.o.cmd /out/obj/
cp spl/u-boot-spl /out/u-boot-spl
cp spl/u-boot-spl.map /out/u-boot-spl.map 2>/dev/null || true
# Analysis only: the SHA-256 of every object file of SPL and of U-Boot proper, so two
# variants can be shown to differ only in the objects their patches touch; SPL's board.o kept.
( cd spl && find . -name '*.o' | LC_ALL=C sort | xargs sha256sum ) > /out/obj/spl-objects.sha256
find . -path ./spl -prune -o -name '*.o' -print | LC_ALL=C sort | xargs sha256sum > /out/obj/proper-objects.sha256
cp spl/board/sunxi/board.o /out/obj/spl-board.o
cp /build/bl31.bin "$STUB/suspend_stub_lpddr3.bin" "$STUB/suspend_stub_lpddr4.bin" /out/
diff -u /out/config-defconfig /out/.config > /out/config-vs-defconfig.diff || true

{
  echo "gcc $(${CROSS}gcc --version | head -1)"
  echo "ld $(${CROSS}ld --version | head -1)"
  echo "make $(make --version | head -1)"
  echo "python $(python3 --version)"
  echo "swig $(swig -version | grep -m1 Version)"
  echo "dtc $(dtc --version)"
  echo "spl_bytes $(stat -c %s spl/sunxi-spl.bin)"
  echo "loader_bytes $(stat -c %s u-boot-sunxi-with-spl.bin)"
  echo "uboot_banner $(strings -n 8 u-boot.bin | grep -m1 '^U-Boot 2026\.01')"
  echo "spl_banner $(strings -n 8 spl/u-boot-spl.bin | grep -m1 '^U-Boot SPL 2026\.01')"
  echo "bl31_version $(strings -n 6 /build/bl31.bin | grep -m1 'v2\.12\.0')"
  echo "bl31_built $(strings -n 6 /build/bl31.bin | grep -m1 'Built : ')"
  echo "series $(cd /chip && ls *.patch | tr '\n' ' ')"
  echo "tf_a_extra ${TFA_ARGS[*]:-(none)}"
  echo "elapsed_seconds $(( $(date +%s) - start ))"
} > /out/info.txt
cat /out/info.txt
INNER
  CURRENT=""
  (cd "$out" && shasum -a 256 u-boot-sunxi-with-spl.bin .config bl31.bin suspend_stub_lpddr3.bin \
     suspend_stub_lpddr4.bin sunxi-spl.bin u-boot.dtb u-boot u-boot-spl > sha256)
  check_loader "$out/u-boot-sunxi-with-spl.bin" "$out/.config" | tee "$out/check.txt"
}

ensure_image
mkdir -p "$OUT_ROOT"
for v in "${VARIANTS[@]}"; do
  build_one "$v" "$OUT_ROOT/$v" a
done
if [ "$REPRO" = 1 ]; then
  for v in "${VARIANTS[@]}"; do
    build_one "$v" "$OUT_ROOT/repro/$v" b
  done
fi

python3 -I - "$ROOT" "$OUT_ROOT" "$REPRO" "$BASE_IMAGE" "$SNAPSHOT" \
  "$(docker image inspect --format '{{.Id}}' "$IMAGE")" "$IMAGE" "$SOURCE_DATE_EPOCH" \
  "${VARIANTS[@]}" <<'PY'
import hashlib, json, os, sys
root, out, repro, base, snap, image_id, image_tag, epoch, *variants = sys.argv[1:]

def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

def entry(path):
    return {"path": os.path.relpath(path, root), "sha256": sha(path), "size": os.path.getsize(path)}

compared = ("u-boot-sunxi-with-spl.bin", ".config", "bl31.bin", "suspend_stub_lpddr3.bin",
            "suspend_stub_lpddr4.bin", "sunxi-spl.bin", "u-boot.dtb", "u-boot", "u-boot-spl")
pins = {
    "note": "Written by tools/build_loader_h700.sh. Built, never booted.",
    "container": {"base_image": base, "debian_snapshot": snap, "image_tag": image_tag,
                  "image_id": image_id, "platform": "linux/arm64"},
    "SOURCE_DATE_EPOCH": int(epoch),
    "variants": {},
}
for v in variants:
    d = os.path.join(out, v)
    info = dict(line.rstrip("\n").split(" ", 1) for line in open(os.path.join(d, "info.txt")) if " " in line)
    var = {name: entry(os.path.join(d, name)) for name in compared}
    var["info"] = info
    if repro == "1":
        r = os.path.join(out, "repro", v)
        var["second_build_identical"] = {n: sha(os.path.join(d, n)) == sha(os.path.join(r, n)) for n in compared}
    pins["variants"][v] = var
with open(os.path.join(out, "pins.json"), "w") as fh:
    json.dump(pins, fh, indent=2)
    fh.write("\n")
bad = [(v, n) for v, var in pins["variants"].items()
       for n, ok in var.get("second_build_identical", {}).items() if not ok]
for v, var in pins["variants"].items():
    print(v, var["u-boot-sunxi-with-spl.bin"]["sha256"], var["u-boot-sunxi-with-spl.bin"]["size"],
          var.get("second_build_identical"))
if bad:
    sys.exit("not reproduced: %s" % bad)
PY
echo "== done: $OUT_ROOT"
