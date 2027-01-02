# ParaLLEl N64, the libretro core parallel_n64_libretro.so, for one chip (tools/pkg.py: libretro-parallel-n64:rk3326, libretro-parallel-n64:h700):
# packages/libretro-parallel-n64/package.json. The helpers (unpack, run, check_flag, put, mesa) are
# packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
mesa parallel_n64
unpack parallel_n64 'parallel_n64-*.tar.gz'; cd /build/parallel_n64
for p in /in/packages/libretro-parallel-n64/patches/[0-9][0-9][0-9][0-9]-*.patch; do
  patch -p1 < "$p" >> /out/parallel_n64-patch.log 2>&1 \
    || { cat /out/parallel_n64-patch.log; echo "FAILED parallel_n64: patch"; exit 1; }
done
if grep -qiE 'fuzz|offset|reject|fail' /out/parallel_n64-patch.log; then
  cat /out/parallel_n64-patch.log; echo "FAILED parallel_n64: patch"; exit 1; fi
# GLES 2 (gln64, glide64, rice), arm64 dynarec; ParaLLEl RDP and RSP (Vulkan) off. GLideN64 is left out, as it was
# when the makefile had none for GLES 2: Mupen64Plus-Next has it, and with its Vulkan renderer the core is 1.8 MB
# larger. The core's options still name it.
# Angrylion stays in (the unix block sets HAVE_THR_AL=1): with HAVE_THR_AL=0 the link fails,
# since rsp-hle calls angrylion_streaming_dlist and rs_set_fog_block unconditionally.
# Angrylion has no licence file in this tree.
run parallel_n64 env CFLAGS="$CPU" CXXFLAGS="$CPU" make -j"$J" platform=unix FORCE_GLES=1 \
    HAVE_PARALLEL=0 HAVE_PARALLEL_RSP=0 HAVE_GLIDEN64=0 GIT_VERSION=" 684187a" V=1
check_flag parallel_n64; put parallel_n64_libretro.so parallel_n64_libretro.so
