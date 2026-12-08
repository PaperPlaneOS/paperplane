# ppupdate, the update installer (packages/ppupdate/ppupdate.c, sha256.h), with Monocypher's Ed25519 check and
# zstd's decompressor: a static aarch64 musl program. Runs in the musl SDK (tools/pkg.py: /dl the sources).
# Only the files sources.txt names are taken from the archives, and only their .c files are compiled: no upstream
# script or makefile runs. Fixed paths, stripped, no build id: a rebuild gives the same bytes.
set -eu
mkdir /tmp/b
cd /tmp/b
for archive in monocypher-4.0.3.tar.gz zstd-1.5.7.tar.gz; do
  grep "^$archive " /in/packages/ppupdate/sources.txt | cut -d' ' -f2 >"$archive.list"
  tar -xzf "/dl/$archive" -T "$archive.list"
done
cp /in/packages/ppupdate/ppupdate.c /in/packages/ppupdate/sha256.h /tmp/b/
M=monocypher-4.0.3/src
Z=zstd-1.5.7/lib
CFLAGS="-std=gnu11 -Os -mcpu=cortex-a35 -fno-pie -ffunction-sections -fdata-sections"
# zstd: decompression only, portable C (no assembly), no legacy formats, no tracing hooks, one thread.
ZFLAGS="-DZSTD_DISABLE_ASM -DZSTD_LEGACY_SUPPORT=0 -DZSTD_TRACE=0"
gcc $CFLAGS -Wall -Wextra -Werror -I "$M" -I "$M/optional" -I "$Z" -c -o ppupdate.o ppupdate.c
gcc $CFLAGS -I "$M" -c -o monocypher.o "$M/monocypher.c"
gcc $CFLAGS -I "$M" -I "$M/optional" -c -o monocypher-ed25519.o "$M/optional/monocypher-ed25519.c"
for f in common/debug common/entropy_common common/error_private common/fse_decompress common/xxhash \
         common/zstd_common decompress/huf_decompress decompress/zstd_ddict decompress/zstd_decompress \
         decompress/zstd_decompress_block; do
  gcc $CFLAGS $ZFLAGS -c -o "zstd-$(basename "$f").o" "$Z/$f.c"
done
gcc -static -no-pie -Wl,--gc-sections -Wl,--build-id=none -s -o /out/ppupdate \
  ppupdate.o monocypher.o monocypher-ed25519.o zstd-*.o
apk info -v 2>/dev/null | grep -E "^(gcc|musl|musl-dev|binutils)-[0-9]" | sort >/out/toolchain.txt
gcc --version | head -1 >>/out/toolchain.txt
