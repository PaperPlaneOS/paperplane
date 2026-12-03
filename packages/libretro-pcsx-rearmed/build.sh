# PCSX ReARMed, the libretro core pcsx_rearmed_libretro.so, for one chip (tools/pkg.py: libretro-pcsx-rearmed:rk3326, libretro-pcsx-rearmed:h700):
# packages/libretro-pcsx-rearmed/package.json. The helpers (unpack, run, check_flag, put) are
# packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
unpack pcsx_rearmed 'pcsx_rearmed-*.tar.gz'; cd /build/pcsx_rearmed
# ARCH comes from the compiler, giving the ari64 dynarec. USE_MINIZ (its default) keeps
# zlib inside the core: the device has no libz.
run pcsx_rearmed env CFLAGS="$CPU" make -j"$J" -f Makefile.libretro platform=unix USE_MINIZ=1
grep -q 'new_dynarec' /out/pcsx_rearmed.log || { echo "pcsx_rearmed: no dynarec"; exit 1; }
check_flag pcsx_rearmed; put pcsx_rearmed_libretro.so pcsx_rearmed_libretro.so
