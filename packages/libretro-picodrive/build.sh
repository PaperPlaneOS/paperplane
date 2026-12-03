# PicoDrive, the libretro core picodrive_libretro.so, for one chip (tools/pkg.py: libretro-picodrive:rk3326, libretro-picodrive:h700):
# packages/libretro-picodrive/package.json. The helpers (unpack, run, check_flag, put) are
# packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
unpack picodrive 'picodrive-*.tar.gz'
sub picodrive 'picodrive_libchdr-*.tar.gz' pico/cd/libchdr
sub picodrive 'picodrive_emu2413-*.tar.gz' pico/sound/emu2413
sub picodrive 'picodrive_dr_libs-*.tar.gz' platform/common/dr_libs
sub picodrive 'picodrive_libpicofe-*.tar.gz' platform/libpicofe
cd /build/picodrive
run picodrive env CFLAGS="$CPU" make -j"$J" -f Makefile.libretro platform=unix GIT_REVISION=-b0be121
check_flag picodrive; put picodrive_libretro.so picodrive_libretro.so
