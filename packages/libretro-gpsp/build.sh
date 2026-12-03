# gpSP, the libretro core gpsp_libretro.so, for one chip (tools/pkg.py: libretro-gpsp:rk3326, libretro-gpsp:h700):
# packages/libretro-gpsp/package.json. The helpers (unpack, run, check_flag, put) are
# packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
unpack gpsp 'gpsp-*.tar.gz'; cd /build/gpsp
# arm64 dynarec. MMAP_JIT_CACHE comes with it on unix.
run gpsp env CFLAGS="$CPU" make -j"$J" platform=unix CPU_ARCH=arm64 HAVE_DYNAREC=1
for d in -DHAVE_DYNAREC -DARM64_ARCH -DMMAP_JIT_CACHE; do grep -q -- "$d" /out/gpsp.log || { echo "gpsp: no $d"; exit 1; }; done
check_flag gpsp; put gpsp_libretro.so gpsp_libretro.so
