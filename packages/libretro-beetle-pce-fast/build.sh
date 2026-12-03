# Beetle PCE Fast (Mednafen PC Engine), the libretro core mednafen_pce_fast_libretro.so, for one chip (tools/pkg.py: libretro-beetle-pce-fast:rk3326, libretro-beetle-pce-fast:h700):
# packages/libretro-beetle-pce-fast/package.json. The helpers (unpack, run, check_flag, put) are
# packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
unpack pce_fast 'pce_fast-*.tar.gz'; cd /build/pce_fast
run pce_fast env CFLAGS="$CPU" CXXFLAGS="$CPU" make -j"$J" platform=unix
check_flag pce_fast; put mednafen_pce_fast_libretro.so mednafen_pce_fast_libretro.so
