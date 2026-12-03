# FCEUmm, the libretro core fceumm_libretro.so, for one chip (tools/pkg.py: libretro-fceumm:rk3326, libretro-fceumm:h700):
# packages/libretro-fceumm/package.json. The helpers (unpack, run, check_flag, put) are
# packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
unpack fceumm 'fceumm-*.tar.gz'; cd /build/fceumm
run fceumm env CFLAGS="$CPU" make -j"$J" -f Makefile.libretro platform=unix
check_flag fceumm; put fceumm_libretro.so fceumm_libretro.so
