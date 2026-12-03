# Beetle WonderSwan (Mednafen WonderSwan), the libretro core mednafen_wswan_libretro.so, for one chip (tools/pkg.py: libretro-beetle-wswan:rk3326, libretro-beetle-wswan:h700):
# packages/libretro-beetle-wswan/package.json. The helpers (unpack, run, check_flag, put) are
# packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
unpack wswan 'wswan-*.tar.gz'; cd /build/wswan
run wswan env CFLAGS="$CPU" CXXFLAGS="$CPU" make -j"$J" platform=unix
check_flag wswan; put mednafen_wswan_libretro.so mednafen_wswan_libretro.so
