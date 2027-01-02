# The build inside the container of tools/build_loader_a133p.sh: /src the source archives, /repo this repository (read
# only), /out the output with plan.txt. BUILD_DIR is where the sources are unpacked.
set -euo pipefail
CROSS=aarch64-linux-gnu-
BUILD_DIR="${BUILD_DIR:-/build}"
get() { awk -v k="$1" '$1 == k { sub(/^[^ ]+ /, ""); print }' /out/plan.txt; }
mkdir -p "$BUILD_DIR"
cd "$BUILD_DIR"
tar -xzf "/src/$(get uboot_saved_as)"
tar -xzf "/src/$(get tfa_saved_as)"
TFA="$BUILD_DIR/$(get tfa_unpacks_to)"
UBOOT="$BUILD_DIR/$(get uboot_unpacks_to)"

apply() {  # apply <tree> <patch>: exactly, nothing left behind
  echo "== applying $(basename "$2")"
  patch -d "$1" -p1 --fuzz=0 --no-backup-if-mismatch < "$2"
}
while read -r p; do apply "$TFA" "/repo/$p"; done < <(get tfa_patch)
while read -r p; do apply "$UBOOT" "/repo/$p"; done < <(get patch)
if find "$TFA" "$UBOOT" -name '*.rej' -o -name '*.orig' | grep -q .; then
  echo "leftover .rej or .orig files" >&2; exit 1
fi

read -r -a TFA_ARGS <<< "$(get tfa_args)"
PLAT="$(get tfa_platform)"
make -C "$TFA" -j"$JOBS" CROSS_COMPILE="$CROSS" PLAT="$PLAT" "${TFA_ARGS[@]}" bl31
cp "$TFA/build/$PLAT/release/bl31.bin" "$BUILD_DIR/bl31.bin"

cd "$UBOOT"
export CROSS_COMPILE="$CROSS"
FRAG="/repo/$(get fragment)"
make "$(get defconfig)"
scripts/kconfig/merge_config.sh -m -O . .config "$FRAG"
make olddefconfig
while IFS= read -r line; do
  case "$line" in
    CONFIG_*=*) grep -qxF -- "$line" .config || { echo "fragment line not taken: $line" >&2; exit 1; } ;;
    "# CONFIG_"*" is not set") sym="${line#\# }"; sym="${sym%% *}"
      if grep -q "^$sym=" .config; then echo "fragment line not taken: $line" >&2; exit 1; fi ;;
  esac
done < "$FRAG"
make -j"$JOBS" BL31="$BUILD_DIR/bl31.bin" SCP=/dev/null HOSTSTRIP=true
cp u-boot-sunxi-with-spl.bin spl/sunxi-spl.bin .config "$BUILD_DIR/bl31.bin" /out/
