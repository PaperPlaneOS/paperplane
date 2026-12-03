# ParaLLEl N64, the libretro core parallel_n64_libretro.so, for one chip (tools/pkg.py: libretro-parallel-n64:rk3326, libretro-parallel-n64:h700):
# packages/libretro-parallel-n64/package.json. The helpers (unpack, run, check_flag, put, mesa) are
# packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
mesa parallel_n64
unpack parallel_n64 'parallel_n64-*.tar.gz'; cd /build/parallel_n64
# GLES 2 (gln64, glide64, rice, GLideN64), arm64 dynarec; ParaLLEl RDP and RSP (Vulkan) off.
# Angrylion stays in (the unix block sets HAVE_THR_AL=1): with HAVE_THR_AL=0 the link fails,
# since rsp-hle calls angrylion_streaming_dlist and rs_set_fog_block unconditionally.
# Angrylion has no licence file in this tree.
run parallel_n64 env CFLAGS="$CPU" CXXFLAGS="$CPU" make -j"$J" platform=unix FORCE_GLES=1 \
    HAVE_PARALLEL=0 HAVE_PARALLEL_RSP=0 GIT_VERSION=" 7c5fcd0" V=1
check_flag parallel_n64; put parallel_n64_libretro.so parallel_n64_libretro.so
