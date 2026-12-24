# FinalBurn Neo, the libretro core fbneo_libretro.so, for one chip (tools/pkg.py: libretro-fbneo:rk3326, libretro-fbneo:h700).
. /in/packages/libretro/core.sh
unpack fbneo 'fbneo-*.tar.gz'; cd /build/fbneo/src/burner/libretro
# The driver tables need over a million relocations: packed, there are 26 MB less to read from the card at each start.
run fbneo env CFLAGS="$CPU" CXXFLAGS="$CPU" LDFLAGS="-Wl,-z,pack-relative-relocs" make -j"$J" platform=unix \
    GIT_VERSION=c552b2d GIT_DATE=261223
check_flag fbneo; put fbneo_libretro.so fbneo_libretro.so
readelf -dW /out/fbneo_libretro.so | grep -q '(RELR)' || { echo "FAILED fbneo: relocations not packed"; exit 1; }
