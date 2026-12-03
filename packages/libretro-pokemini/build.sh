# PokeMini, the libretro core pokemini_libretro.so, for one chip (tools/pkg.py: libretro-pokemini:rk3326, libretro-pokemini:h700):
# packages/libretro-pokemini/package.json. The helpers (unpack, run, check_flag, put) are
# packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
unpack pokemini 'pokemini-*.tar.gz'; cd /build/pokemini
run pokemini env CFLAGS="$CPU" make -j"$J" -f Makefile.libretro platform=unix
check_flag pokemini; put pokemini_libretro.so pokemini_libretro.so
