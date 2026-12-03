# Flycast VL, the libretro core flycastvl_libretro.so, for one chip (tools/pkg.py: libretro-flycastvl:rk3326, libretro-flycastvl:h700):
# packages/libretro-flycastvl/package.json. The helpers (unpack, run, check_flag, put, mesa) are
# packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
mesa flycastvl
# Flycast VL, an older libretro/flycast at the pinned commit: its own Makefile. GLES (3 when
# the driver has it), the arm64 dynarec (not the generic JIT), its bundled zlib and libchdr; Vulkan
# off; OpenMP off (no libgomp on the roots). The Makefile empties CFLAGS and CXXFLAGS, so the CPU flag
# goes in with the compiler's name, with -I core/deps/zlib (the bundled zlib is not on its include
# path). GCC 14 makes an implicit function declaration an error in C (core/deps/libzip/mkstemp.c
# calls getpid without <unistd.h>): -Wno-error= gives the warning older GCCs gave. OPTFLAGS replace
# the Makefile's -O3; -Ofast brings libmvec.so.1, which the roots have. SOURCE_DATE_EPOCH: the pinned
# commit's time.
unpack flycastvl 'flycastvl-*.tar.gz'; cd /build/flycastvl
# Every chip: PaperPlane's idxrange patch (glDrawRangeElements with each draw's exact index range;
# packages/libretro-flycastvl/patches/0001-idxrange.patch says why), applied exactly: any offset, fuzz or reject in flycastvl-patch.log
# stops the build.
patch -p1 < /in/packages/libretro-flycastvl/patches/0001-idxrange.patch > /out/flycastvl-patch.log 2>&1 \
  || { cat /out/flycastvl-patch.log; echo "FAILED flycastvl: patch"; exit 1; }
if grep -qiE 'fuzz|offset|reject|fail' /out/flycastvl-patch.log; then
  cat /out/flycastvl-patch.log; echo "FAILED flycastvl: patch"; exit 1; fi
run flycastvl env SOURCE_DATE_EPOCH=1633314013 \
    make -j"$J" CC="gcc $CPU -I/build/flycastvl/core/deps/zlib -Wno-error=implicit-function-declaration" \
    CXX="g++ $CPU -I/build/flycastvl/core/deps/zlib" platform=unix FORCE_GLES=1 HAVE_VULKAN=0 \
    HAVE_OPENMP=0 WITH_DYNAREC=arm64 HAVE_GENERIC_JIT=0 GIT_VERSION="-4a913e0" V=1 \
    OPTFLAGS="-Ofast -fno-stack-protector -fno-ident -fomit-frame-pointer -fmerge-all-constants -mno-outline-atomics"
grep -q 'rec_arm64' /out/flycastvl.log || { echo "flycastvl: no arm64 dynarec"; exit 1; }
check_flag flycastvl; put flycast_libretro.so flycastvl_libretro.so
