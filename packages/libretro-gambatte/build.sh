# Gambatte, the libretro core gambatte_libretro.so, for one chip (tools/pkg.py: libretro-gambatte:rk3326, libretro-gambatte:h700):
# packages/libretro-gambatte/package.json. The helpers (unpack, run, check_flag, put) are
# packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
unpack gambatte 'gambatte-*.tar.gz'; cd /build/gambatte
run gambatte env CFLAGS="$CPU" CXXFLAGS="$CPU" make -j"$J" -f Makefile.libretro platform=unix
check_flag gambatte; put gambatte_libretro.so gambatte_libretro.so
