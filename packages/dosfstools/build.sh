# fsck.fat for the card (the start-up FAT repair): dosfstools 4.2's checker with packages/dosfstools/patches, a static
# aarch64 musl program. One program serves every device: the RK3326 (Cortex-A35) and H700 (Cortex-A53) are both
# ARMv8.0-A. Runs in the musl SDK with make (tools/pkg.py: /dl the source). Fixed build path, stripped, no build id:
# a rebuild gives the same bytes.
set -eu
mkdir /tmp/b
cd /tmp/b
tar -xzf /dl/dosfstools-4.2.tar.gz
cd dosfstools-4.2
for p in /in/packages/dosfstools/patches/*.patch; do patch -p1 -i "$p" >>/out/patch.log 2>&1 || { cat /out/patch.log; exit 1; }; done
if grep -qiE 'fuzz|offset' /out/patch.log; then cat /out/patch.log; exit 1; fi
# Without iconv: short names are read as code page 850 (the default of fsck.fat) from its own table
# (src/charconv.c, the !HAVE_ICONV half), which it also falls back to when iconv has no CP850.
CFLAGS="-Os -mcpu=cortex-a35 -ffunction-sections -fdata-sections -fno-pie" \
  LDFLAGS="-static -no-pie -Wl,--gc-sections -Wl,--build-id=none" \
  ./configure --disable-atari-check --without-iconv >/out/configure.log 2>&1
make -j4 -C src fsck.fat >/out/make.log 2>&1
strip -o /out/fsck.fat src/fsck.fat
apk info -v 2>/dev/null | grep -E "^(gcc|musl|musl-dev|binutils|make)-[0-9]" | sort >/out/toolchain.txt
gcc --version | head -1 >>/out/toolchain.txt
