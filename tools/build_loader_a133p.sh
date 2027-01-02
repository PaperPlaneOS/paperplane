#!/bin/bash
# Build the A133P boot loaders (the TrimUI Brick's) inside a throwaway arm64 Docker container.
#
#   tools/build_loader_a133p.sh [b1|b1plain ...]      # default: both
#
# The recipe is chips/a133p/loader/loader.json, with U-Boot's source and patches in packages/u-boot-sunxi. All patches
# apply with no fuzz, and every line of a loader's fragment must reach the final .config. Sources come from the download
# cache (tools/fetch.py); the container has no network. Build path, time, user, host, TZ and locale are fixed.
# Output: work/loader-build/a133p/<loader>/ (OUT_ROOT): u-boot-sunxi-with-spl.bin, .config, bl31.bin, logs, sha256.
#
# Environment: JOBS (default 12), OUT_ROOT, SRC_DIR (default work/src/loader-a133p).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT_ROOT="${OUT_ROOT:-$ROOT/work/loader-build/a133p}"
SRC_DIR="${SRC_DIR:-$ROOT/work/src/loader-a133p}"
JOBS="${JOBS:-12}"
SOURCE_DATE_EPOCH=1794441600

# plan <loader>: the recipe as shell words, one "key value" per line, checked (python3 -I, the JSON read as data).
plan() {
  python3 -I - "$ROOT" "$1" <<'PY'
import json, os, sys
root, name = sys.argv[1:]
def load(rel):
    with open(os.path.join(root, rel)) as fh:
        return json.load(fh)
r = load("chips/a133p/loader/loader.json")
if name not in r["loaders"]:
    sys.exit(f"no loader {name}: {', '.join(r['loaders'])}")
item = r["loaders"][name]
pkg = load(r["sources"]["u-boot"])
folder = "packages/u-boot-sunxi/patches"
shared = [p["file"] for p in pkg["patches"]]
if shared != sorted(os.listdir(os.path.join(root, folder))):
    sys.exit(f"{folder} is not what its package.json lists")
own = "chips/a133p/loader/patches"
if [p["file"] for p in r["patches"]] != sorted(os.listdir(os.path.join(root, own))):
    sys.exit(f"{own} is not what loader.json lists, in number order")
extra = r["start_up_patches"] if item["patches"] == "all" else item["patches"]
for key, src in (("uboot", pkg["source"]), ("tfa", r["sources"]["tf-a"])):
    for field in ("url", "sha256", "saved_as", "unpacks_to"):
        print(f"{key}_{field} {src[field]}")
print("tfa_platform", r["tf_a_platform"])
print("tfa_args", " ".join(r["tf_a_make_args"]))
print("defconfig", item["defconfig"])
print("fragment", item["fragment"])
to_tfa = [f"{own}/{p['file']}" for p in r["patches"] if p.get("to") == "tf-a"]
to_uboot = [f"{own}/{p['file']}" for p in r["patches"] if "to" not in p]
for key, files in (("tfa_patch", to_tfa), ("patch", [f"{folder}/{n}" for n in shared] + to_uboot + extra)):
    for rel in files:
        with open(os.path.join(root, rel), "rb") as fh:
            if not fh.readline().startswith(b"Origin: "):
                sys.exit(f"{rel}: its first line is not Origin:")
        print(key, rel)
PY
}

if [ $# -eq 0 ]; then set -- b1 b1plain; fi
IMAGE="$(python3 -I "$ROOT/tools/sdk.py" image glibc loader | tail -1)"
for loader in "$@"; do
  out="$OUT_ROOT/$loader"
  rm -rf "$out"
  mkdir -p "$out" "$SRC_DIR"
  plan "$loader" > "$out/plan.txt"
  get() { awk -v k="$1" '$1 == k { sub(/^[^ ]+ /, ""); print }' "$out/plan.txt"; }
  for s in uboot tfa; do
    python3 -I "$ROOT/tools/fetch.py" get --url "$(get ${s}_url)" --out "$SRC_DIR/$(get ${s}_saved_as)" \
      --sha256 "$(get ${s}_sha256)"
  done
  echo "== $loader: output $out"
  docker run --rm -i --pull=never --platform linux/arm64 --network none \
    -v "$SRC_DIR:/src:ro" -v "$ROOT:/repo:ro" -v "$out:/out" \
    -e JOBS="$JOBS" -e SOURCE_DATE_EPOCH="$SOURCE_DATE_EPOCH" -e LC_ALL=C.UTF-8 -e TZ=UTC \
    -e USER=paperplane -e HOSTNAME=docker \
    "$IMAGE" bash -s < "$ROOT/chips/a133p/loader/build.sh" 2>&1 | tee "$out/build.log"
  (cd "$out" && sha256sum u-boot-sunxi-with-spl.bin .config bl31.bin sunxi-spl.bin > sha256)
done
