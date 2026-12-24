# fsck.exfat for a games card in the second slot: exfatprogs' checker, unchanged, a static aarch64 musl program. Runs
# in the musl SDK (tools/pkg.py: /dl the source). Without upstream's configure, which wants libblkid for mkfs.exfat;
# the checker needs nothing from config.h on a little-endian machine. Stripped, no build id: a rebuild gives the same
# bytes.
set -eu
mkdir /tmp/b
cd /tmp/b
tar -xzf /dl/exfatprogs-1.4.5.tar.gz
cd exfatprogs-1.4.5
: >config.h
gcc -Os -mcpu=cortex-a35 -ffunction-sections -fdata-sections -fno-pie -fno-common -Wall -I. -Iinclude \
  -static -no-pie -Wl,--gc-sections -Wl,--build-id=none -o fsck.exfat \
  fsck/fsck.c fsck/repair.c lib/libexfat.c lib/exfat_fs.c lib/exfat_dir.c lib/utils.c lib/crc.c >/out/build.log 2>&1
strip -o /out/fsck.exfat fsck.exfat
apk info -v 2>/dev/null | grep -E "^(gcc|musl|musl-dev|binutils)-[0-9]" | sort >/out/toolchain.txt
gcc --version | head -1 >>/out/toolchain.txt
