# mGBA, the libretro core mgba_libretro.so, for one chip (tools/pkg.py: libretro-mgba:rk3326, libretro-mgba:h700):
# packages/libretro-mgba/package.json. The helpers (unpack, run, check_flag, put) are
# packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
unpack mgba 'mgba-*.tar.gz'; cd /build/mgba
# Only the library and the libretro core, every optional dependency off, so that the
# core needs nothing the device lacks.
run mgba sh -c "cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DLIBMGBA_ONLY=ON -DBUILD_LIBRETRO=ON \
    -DBUILD_SHARED=OFF -DBUILD_STATIC=OFF -DUSE_ZLIB=OFF -DUSE_PNG=OFF -DUSE_LIBZIP=OFF -DUSE_MINIZIP=OFF \
    -DUSE_SQLITE3=OFF -DUSE_ELF=OFF -DUSE_LZMA=OFF -DUSE_LUA=OFF -DUSE_JSON_C=OFF -DUSE_FFMPEG=OFF \
    -DUSE_EDITLINE=OFF -DUSE_DISCORD_RPC=OFF -DUSE_EPOXY=OFF -DUSE_FREETYPE=OFF -DENABLE_SCRIPTING=OFF \
    -DBUILD_GL=OFF -DBUILD_GLES2=OFF -DBUILD_GLES3=OFF \
    -DCMAKE_C_FLAGS='$CPU' -DCMAKE_CXX_FLAGS='$CPU' && make -C build -j$J VERBOSE=1 mgba_libretro"
check_flag mgba; put build/mgba_libretro.so mgba_libretro.so
