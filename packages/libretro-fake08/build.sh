# fake-08, the libretro core fake08_libretro.so, for one chip (tools/pkg.py: libretro-fake08:rk3326, libretro-fake08:h700):
# packages/libretro-fake08/package.json. The helpers (unpack, run, check_flag, put) are
# packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
unpack fake08 'fake08-*.tar.gz'
sub fake08 'fake08_z8lua-*.tar.gz' libs/z8lua
cd /build/fake08
for p in /in/packages/libretro-fake08/patches/[0-9][0-9][0-9][0-9]-*.patch; do
  patch -p1 < "$p" >> /out/fake08-patch.log 2>&1 \
    || { cat /out/fake08-patch.log; echo "FAILED fake08: patch"; exit 1; }
done
if grep -qiE 'fuzz|offset|reject|fail' /out/fake08-patch.log; then
  cat /out/fake08-patch.log; echo "FAILED fake08: patch"; exit 1; fi
cd platform/libretro
run fake08 env CFLAGS="$CPU" CXXFLAGS="$CPU" make -j"$J" platform=unix V=1
check_flag fake08; put fake08_libretro.so fake08_libretro.so
