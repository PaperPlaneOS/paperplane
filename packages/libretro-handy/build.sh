# Handy (Atari Lynx), the libretro core handy_libretro.so, for one chip (tools/pkg.py: libretro-handy:rk3326, libretro-handy:h700).
. /in/packages/libretro/core.sh
unpack handy 'handy-*.tar.gz'; cd /build/handy
run handy env CFLAGS="$CPU" CXXFLAGS="$CPU" make -j"$J" platform=unix GIT_VERSION=" bc55d46"
check_flag handy; put handy_libretro.so handy_libretro.so
