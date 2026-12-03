# RACE, the libretro core race_libretro.so, for one chip (tools/pkg.py: libretro-race:rk3326, libretro-race:h700):
# packages/libretro-race/package.json. The helpers (unpack, run, check_flag, put) are
# packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
unpack race 'race-*.tar.gz'; cd /build/race
run race env CFLAGS="$CPU" CXXFLAGS="$CPU" make -j"$J" platform=unix
check_flag race; put race_libretro.so race_libretro.so
