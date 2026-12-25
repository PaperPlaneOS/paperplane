# RetroArch for one chip (tools/pkg.py: retroarch:rk3326, retroarch:h700), in the glibc SDK (set retroarch: Debian
# trixie, GCC 14, glibc 2.41, the roots' own): the pinned source (/dl), PaperPlane's patches in number order
# (packages/retroarch/patches), the configure options of the shipping build (packages/retroarch/variants.sh), the
# chip's CPU flag (CPU, from the recipe's build.chips) the only difference between chips.
# PaperPlane's Mesa install and glvnd's trees (/deps: packages/mesa/pins.json, packages/debian-sets/games-glvnd.json
# and gl-build-debs.json) give the EGL, GLESv2 and GBM headers, pkg-config files and libraries: the roots' own.
#
# Environment: CPU (the -mcpu flag), SOURCE_DATE_EPOCH (RetroArch writes __DATE__ into the binary: the pinned commit's
# time, 2025-11-20 00:17:08 UTC, so that the build repeats byte for byte), JOBS.
# Output in /out: retroarch (stripped), and the build's records config.mk, config.h, configure.log, make.log,
# patch.log, build.txt, elf.txt, features.txt (Mesa is here, so the binary can start: version and features only).
set -eu
: "${CPU:?}"
RA_OUT=/out
P=/in/packages/retroarch
. $P/variants.sh
FLAGS=$(ra_flags ship)
J=${JOBS:-$(nproc)}

# Mesa: EGL, GLESv2 and GBM, at the paths its pkg-config files name (prefix /usr). The Mesa is built with glvnd:
# glvnd's run-time libraries and build files give libEGL and libGLESv2, their headers and pkg-config files.
tar -xzf /deps/mesa-install.tar.gz -C /
for t in /deps/glvnd /deps/gl-build; do cp -a "$t/usr/." /usr/; done
ldconfig
for f in /usr/include/EGL/egl.h /usr/include/GLES2/gl2.h /usr/include/gbm.h; do
  [ -f "$f" ] || { echo "no $f: the build needs glvnd's trees (deps glvnd, gl-build)"; exit 1; }
done

rm -rf /build/ra && mkdir -p /build/ra
tar xzf /dl/retroarch-69a4f0ea1e8aaf442ae4858f2e7f2b31a1776576.tar.gz -C /build/ra --strip-components=1
cd /build/ra
# The patches in number order (each one's first line says its origin). Any offset, fuzz or reject is reported in
# patch.log and stops the build.
: > "$RA_OUT/patch.log"
for p in "$P"/patches/[0-9][0-9][0-9][0-9]-*.patch; do
  patch -p1 < "$p" >> "$RA_OUT/patch.log" 2>&1 || { cat "$RA_OUT/patch.log"; exit 1; }
done
if grep -qiE 'fuzz|offset|reject|fail' "$RA_OUT/patch.log"; then cat "$RA_OUT/patch.log"; exit 1; fi

export CFLAGS="-O2 $CPU -pipe -ffunction-sections -fdata-sections"
export CXXFLAGS="$CFLAGS"
export LDFLAGS="-Wl,--gc-sections -s"
# shellcheck disable=SC2086
./configure $FLAGS > "$RA_OUT/configure.log" 2>&1 || { tail -30 "$RA_OUT/configure.log"; exit 1; }
# shellcheck disable=SC2086
make -j"$J" V=0 $RA_MAKE > "$RA_OUT/make.log" 2>&1 || { tail -60 "$RA_OUT/make.log"; exit 1; }
cp retroarch "$RA_OUT/retroarch"
strip -s "$RA_OUT/retroarch"
cp config.mk config.h "$RA_OUT/"

{
  echo "configure $FLAGS"
  echo "make $RA_MAKE"
  echo "CFLAGS $CFLAGS"
  echo "LDFLAGS $LDFLAGS"
  echo "SOURCE_DATE_EPOCH ${SOURCE_DATE_EPOCH:-}"
  echo "gcc $(gcc --version | head -1)"
  echo "ld $(ld --version | head -1)"
  echo "glibc $(ldd --version | head -1)"
} > "$RA_OUT/build.txt"
{
  echo "size $(stat -c %s "$RA_OUT/retroarch")"
  file -b "$RA_OUT/retroarch"
  readelf -d "$RA_OUT/retroarch" | sed -n 's/.*(NEEDED).*\[\(.*\)\]/needed \1/p'
  readelf -d "$RA_OUT/retroarch" | sed -n 's/.*(\(RUNPATH\|RPATH\)).*\[\(.*\)\]/\1 \2/p'
  readelf -V "$RA_OUT/retroarch" | { grep -o 'Name: [A-Z_]*[0-9.]*' || true; } | sed 's/Name: //' \
    | { grep -E '^(GLIBC|GLIBCXX|CXXABI|GCC)_[0-9]' || true; } \
    | sort -u | sort -t_ -k1,1 -k2,2V | awk -F_ '{v[$1]=$0} END {for (k in v) print "newest " v[k]}' | sort
  readelf -n "$RA_OUT/retroarch" | sed -n 's/.*Build ID: /build_id /p'
} > "$RA_OUT/elf.txt"
{ "$RA_OUT/retroarch" --version 2>&1; "$RA_OUT/retroarch" --features 2>&1; } > "$RA_OUT/features.txt" || true
cat "$RA_OUT/elf.txt"
