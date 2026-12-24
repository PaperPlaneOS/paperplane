# FinalBurn Neo, the libretro core fbneo_libretro.so and its system files fbneo-system.tar, for one chip (tools/pkg.py: libretro-fbneo:rk3326, libretro-fbneo:h700).
. /in/packages/libretro/core.sh
unpack fbneo 'fbneo-*.tar.gz'; cd /build/fbneo/src/burner/libretro
# The driver tables need over a million relocations: packed, there are 26 MB less to read from the card at each start.
run fbneo env CFLAGS="$CPU" CXXFLAGS="$CPU" LDFLAGS="-Wl,-z,pack-relative-relocs" make -j"$J" platform=unix \
    GIT_VERSION=c552b2d GIT_DATE=261223
check_flag fbneo; put fbneo_libretro.so fbneo_libretro.so
readelf -dW /out/fbneo_libretro.so | grep -q '(RELR)' || { echo "FAILED fbneo: relocations not packed"; exit 1; }
# For the menu's lists and the core's high scores: its sets' names and its hiscore.dat, the same for every chip.
mkdir -p /build/system/fbneo
python3 -I /in/packages/libretro-fbneo/names.py "/build/fbneo/dats/FinalBurn Neo (ClrMame Pro XML, Arcade only).dat" \
    /build/system/fbneo/names.txt
cp /build/fbneo/metadata/hiscore.dat /build/system/fbneo/
chmod 644 /build/system/fbneo/*
tar --format=ustar --sort=name --mtime="@$SOURCE_DATE_EPOCH" --owner=0 --group=0 --numeric-owner \
    -cf /out/fbneo-system.tar -C /build/system fbneo
