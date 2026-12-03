# The RK3326 boot loader, U-Boot variant D: the BSP U-Boot (lcdyk0517/Clone-u-boot dd9a5b9, pinned in
# chips/rk3326/chip.json u_boot.source) with the chip's series chips/rk3326/loader/patches/ (patch -p1 --fuzz=0) and
# chips/rk3326/loader/u-boot.fragment merged into odroidgoa_defconfig, packed as uboot.img (4 copies of 1 MiB). Runs in
# the uboot-legacy SDK (tools/pkg.py, VARIANT fastboot-d) with the Linaro GCC 6.3.1 toolchain the SDK carries, copied to
# /build/toolchain. The build stamp (SOURCE_DATE_EPOCH) is formatted in +0800 by the date shim below, as the original
# build was, and uboot.img is packed by the vendor's tools/rk_tools/tools/loaderimage (x86, run only in the container).
set -euo pipefail
[ "${VARIANT:-}" = fastboot-d ] || { echo "VARIANT is fastboot-d" >&2; exit 2; }
LOCALVERSION=-gdd9a5b9-pp1d
JOBS="${JOBS:-10}"
mkdir -p /build/u-boot /build/toolchain /build/shim
tar -xz -C /build/u-boot --strip-components=1 --no-same-owner < /dl/Clone-u-boot-dd9a5b9.tar.gz
cp -a /opt/gcc-linaro-6.3.1/. /build/toolchain/
# GNU date with -u dropped and the zone fixed at +0800. U-Boot's Makefile tries
# gdate, date.gnu and date in turn and keeps the last that works, so both names.
cat > /build/shim/date <<'SHIM'
#!/bin/bash
a=()
for x in "$@"; do [ "$x" = "-u" ] || a+=("$x"); done
TZ=CST-8 exec /bin/date "${a[@]}"
SHIM
chmod +x /build/shim/date
cp /build/shim/date /build/shim/gdate
cd /build/u-boot
export PATH=/build/shim:/build/toolchain/bin:$PATH ARCH=arm CROSS_COMPILE=aarch64-linux-gnu-
for p in /in/chips/rk3326/loader/patches/*.patch; do
  echo "== applying $(basename "$p")"
  patch -p1 --fuzz=0 < "$p"
done
make HOSTCC="gcc -fcommon" odroidgoa_defconfig
cp .config /out/config.defconfig
echo "== merging u-boot.fragment"
scripts/kconfig/merge_config.sh -m .config /in/chips/rk3326/loader/u-boot.fragment
make HOSTCC="gcc -fcommon" olddefconfig
# olddefconfig drops an option it cannot honour without saying so: check each one.
for want in CONFIG_ENV_IS_NOWHERE CONFIG_SILENT_CONSOLE; do
  grep -qx "$want=y" .config || { echo "$want is not on in .config" >&2; exit 1; }
done
for off in CONFIG_ENV_IS_IN_MMC CONFIG_ROCKCHIP_VENDOR_PARTITION CONFIG_SYS_MALLOC_CLEAR_ON_INIT; do
  if grep -qx "$off=y" .config; then echo "$off is still on in .config" >&2; exit 1; fi
done
cp .config /out/config
make HOSTCC="gcc -fcommon" LOCALVERSION="$LOCALVERSION" -j"$JOBS"
size=$(stat -c %s u-boot.bin)
# 4 copies of 1 MiB, each a 2 KiB header plus u-boot.bin padded to 4 bytes.
max=$((1024 * 1024 - 2048))
echo "u-boot.bin $size bytes, limit $max"
[ "$size" -le "$max" ] || { echo "u-boot.bin is over the 1 MiB copy" >&2; exit 1; }
./tools/rk_tools/tools/loaderimage --pack --uboot u-boot.bin uboot.img 0x00200000 --size 1024 4
cp uboot.img u-boot.bin u-boot System.map /out/
{
  aarch64-linux-gnu-gcc --version | head -1
  echo "SOURCE_DATE_EPOCH=$SOURCE_DATE_EPOCH LOCALVERSION=$LOCALVERSION"
  echo "u-boot.bin $size"
  sha256sum /out/uboot.img /out/u-boot.bin
} | tee /out/build-info.txt
