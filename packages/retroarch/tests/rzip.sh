#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Linux host, with a C compiler and zlib headers. Pass a patched RetroArch tree.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cd "${1:?pass the RetroArch source directory}/libretro-common"
zstd=../deps/zstd/lib
cc -O1 -DHAVE_ZLIB -DHAVE_ZSTD -DZSTD_DISABLE_ASM -Iinclude -I"$zstd" \
   -ffunction-sections -fdata-sections -Wl,--gc-sections "$here/rzip.c" \
   streams/{file_stream,interface_stream,rzip_stream,memory_stream,trans_stream,trans_stream_zlib}.c \
   vfs/vfs_implementation.c file/{file_path,file_path_io}.c string/stdstring.c compat/compat_strl.c \
   "$zstd"/common/{entropy_common,error_private,fse_decompress,zstd_common,xxhash}.c \
   "$zstd"/compress/{fse_compress,hist,huf_compress,zstd_compress,zstd_compress_literals,zstd_compress_sequences,zstd_compress_superblock,zstd_double_fast,zstd_fast,zstd_lazy,zstd_ldm,zstd_opt}.c \
   "$zstd"/decompress/{huf_decompress,zstd_ddict,zstd_decompress,zstd_decompress_block}.c \
   -lz -o "$tmp/test"
cd "$tmp"
./test
