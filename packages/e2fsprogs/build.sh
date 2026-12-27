# e2fsck for a games card in the second slot: e2fsprogs' checker, a static aarch64 musl program. Runs in the musl SDK
# (tools/pkg.py: /dl the source). Only e2fsck and the libraries it needs are built; no NLS, uuid daemon, shared
# libraries or other tools. Stripped, no build id: a rebuild gives the same bytes.
set -eu
mkdir /tmp/b
cd /tmp/b
tar -xJf /dl/e2fsprogs-1.47.4.tar.xz
cd e2fsprogs-1.47.4
CFLAGS="-Os -mcpu=cortex-a35 -ffunction-sections -fdata-sections -fno-pie -fno-common" \
LDFLAGS="-static -no-pie -Wl,--gc-sections -Wl,--build-id=none" \
./configure --disable-nls --disable-elf-shlibs --enable-libuuid --enable-libblkid --disable-uuidd \
  --without-libarchive --disable-fuse2fs --disable-debugfs --disable-imager --disable-resizer --disable-defrag \
  --disable-fsck --disable-e2initrd-helper --disable-tdb >/out/configure.log 2>&1
make -j"${JOBS:-4}" libs >/out/make.log 2>&1
make -j"${JOBS:-4}" -C e2fsck e2fsck >>/out/make.log 2>&1
strip -o /out/e2fsck e2fsck/e2fsck
apk info -v 2>/dev/null | grep -E "^(gcc|musl|musl-dev|binutils|make)-[0-9]" | sort >/out/toolchain.txt
gcc --version | head -1 >>/out/toolchain.txt
