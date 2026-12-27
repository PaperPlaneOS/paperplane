# Beetle Supafaust, an optional SNES core. Keep the upstream filename.
. /in/packages/libretro/core.sh
unpack supafaust 'supafaust-*.tar.gz'; cd /build/supafaust
run supafaust env CXXFLAGS="$CPU" make -j"$J" platform=unix
check_flag supafaust
put mednafen_supafaust_libretro.so mednafen_supafaust_libretro.so
