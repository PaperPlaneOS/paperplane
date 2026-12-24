# Stella (Atari 2600), the libretro core stella_libretro.so, for one chip (tools/pkg.py: libretro-stella:rk3326, libretro-stella:h700).
. /in/packages/libretro/core.sh
unpack stella 'stella-*.tar.gz'; cd /build/stella/src/os/libretro
# GET_STATIC_ARG emptied: the image's shared libstdc++, as the other cores.
run stella env CXXFLAGS="$CPU" make -j"$J" platform=unix GIT_VERSION=" d55b1ae" GET_STATIC_ARG=
check_flag stella; put stella_libretro.so stella_libretro.so
