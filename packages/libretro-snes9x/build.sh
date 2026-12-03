# Snes9x, the libretro core snes9x_libretro.so, for one chip (tools/pkg.py: libretro-snes9x:rk3326, libretro-snes9x:h700):
# packages/libretro-snes9x/package.json. The helpers (unpack, run, check_flag, put) are
# packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
unpack snes9x 'snes9x-*.tar.gz'; cd /build/snes9x/libretro
run snes9x env CFLAGS="$CPU" CXXFLAGS="$CPU" make -j"$J" platform=unix
check_flag snes9x; put snes9x_libretro.so snes9x_libretro.so
