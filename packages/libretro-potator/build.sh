# Potator (Watara Supervision), the libretro core potator_libretro.so, for one chip (tools/pkg.py: libretro-potator:rk3326, libretro-potator:h700):
# packages/libretro-potator/package.json. The helpers (unpack, run, check_flag, put) are packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
unpack potator 'potator-*.tar.gz'; cd /build/potator/platform/libretro
run potator env CFLAGS="$CPU" make -j"$J" platform=unix
check_flag potator; put potator_libretro.so potator_libretro.so
