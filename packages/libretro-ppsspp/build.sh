# PPSSPP, the libretro core ppsspp_libretro.so and its system files ppsspp-system.tar, for one chip (tools/pkg.py:
# libretro-ppsspp:rk3326, libretro-ppsspp:h700): packages/libretro-ppsspp/package.json. The helpers (unpack, sub, run,
# check_flag, put, mesa) are packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
mesa ppsspp
# The pinned commit and the submodules the libretro build uses, each at its path (package.json's sources).
unpack ppsspp 'ppsspp-*.tar.gz'
sub ppsspp 'ppsspp_libretro_common-*.tar.gz' libretro/libretro-common
sub ppsspp 'ppsspp_armips-*.tar.gz' ext/armips
sub ppsspp 'ppsspp_armips_filesystem-*.tar.gz' ext/armips/ext/filesystem
sub ppsspp 'ppsspp_glslang-*.tar.gz' ext/glslang
sub ppsspp 'ppsspp_spirv_cross-*.tar.gz' ext/SPIRV-Cross
sub ppsspp 'ppsspp_rcheevos-*.tar.gz' ext/rcheevos
sub ppsspp 'ppsspp_libchdr-*.tar.gz' ext/libchdr
sub ppsspp 'ppsspp_zstd-*.tar.gz' ext/zstd
sub ppsspp 'ppsspp_cpu_features-*.tar.gz' ext/cpu_features
sub ppsspp 'ppsspp_lua-*.tar.gz' ext/lua
sub ppsspp 'ppsspp_aemu_postoffice-*.tar.gz' ext/aemu_postoffice
sub ppsspp 'ppsspp_rapidjson-*.tar.gz' ext/rapidjson
# Headers only: Common/VR's OpenXR and Core/Util/PortManager.h's miniupnpc (UPnP off), nothing of either linked.
sub ppsspp 'ppsspp_openxr_sdk-*.tar.gz' ext/OpenXR-SDK
sub ppsspp 'ppsspp_miniupnp-*.tar.gz' ext/miniupnp
cd /build/ppsspp
[ -f libretro/libretro.cpp ] && [ -f ext/ffmpeg-build/CMakeLists.txt ] || { echo "FAILED ppsspp: not PPSSPP's tree"; exit 1; }
# Every chip: PaperPlane's patches (packages/libretro-ppsspp/patches, each says why), in number order, applied exactly:
# any offset, fuzz or reject in ppsspp-patch.log stops the build.
for p in /in/packages/libretro-ppsspp/patches/[0-9][0-9][0-9][0-9]-*.patch; do
  patch -p1 < "$p" >> /out/ppsspp-patch.log 2>&1 || { cat /out/ppsspp-patch.log; echo "FAILED ppsspp: patch $p"; exit 1; }
done
if grep -qiE 'fuzz|offset|reject|fail' /out/ppsspp-patch.log; then
  cat /out/ppsspp-patch.log; echo "FAILED ppsspp: patch"; exit 1; fi
# An archive has no .git: the version the core reports (git describe at the pinned commit) goes into git-version.cmake.
VERSION=v1.20.4-5649-gad7d2994
sed -i "s/^set(GIT_VERSION \"unknown\")/set(GIT_VERSION \"$VERSION\")/" git-version.cmake
grep -q "\"$VERSION\"" git-version.cmake || { echo "FAILED ppsspp: version"; exit 1; }
# The chip's flag in every compile line (assembler files too) and -mno-outline-atomics: atomics inline, as the A35 and
# the A53 have no LSE (ROCKNIX's ppsspp-lr patch 005 does the same).
CCF="$CPU -mno-outline-atomics"
# The libretro core: GLES through RetroArch's context (no EGL of its own), no Vulkan (Panfrost has none for the
# Mali-G31), the ARM64 JIT (PPSSPP's IR-based one, its JIT on aarch64), FFmpeg from PPSSPP's copy (ext/ffmpeg, built by its CMake with
# nothing GPL enabled), every other library its bundled copy (not the SDK's zlib, X11, zstd or libpng). GLESv2 and EGL
# are named on the link line: the core calls GL directly, and without them it does not name the libraries it needs.
run ppsspp sh -c "cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DLIBRETRO=ON -DUSING_GLES2=ON -DUSING_EGL=OFF \
    -DUSING_FBDEV=OFF -DVULKAN=OFF -DUSING_X11_VULKAN=OFF -DUSE_WAYLAND_WSI=OFF -DUSE_VULKAN_DISPLAY_KHR=OFF \
    -DUSE_FFMPEG=ON -DUSE_SYSTEM_FFMPEG=OFF -DUSE_DISCORD=OFF -DUSE_MINIUPNPC=OFF -DUNITTEST=OFF -DHEADLESS=OFF \
    -DSIMULATOR=OFF -DUSING_QT_UI=OFF -DBUILD_SHARED_LIBS=OFF -DANDROID=OFF -DWIN32=OFF -DAPPLE=OFF \
    -DUSE_SYSTEM_ZSTD=OFF -DUSE_SYSTEM_LIBPNG=OFF -DCMAKE_DISABLE_FIND_PACKAGE_ZLIB=ON \
    -DCMAKE_DISABLE_FIND_PACKAGE_X11=ON -DCMAKE_C_COMPILER=gcc -DCMAKE_CXX_COMPILER=g++ \
    -DCMAKE_CXX_STANDARD_LIBRARIES='-lGLESv2 -lEGL' \
    -DCMAKE_C_FLAGS='$CCF' -DCMAKE_CXX_FLAGS='$CCF' -DCMAKE_ASM_FLAGS='$CCF' \
  && make -C build -j$J VERBOSE=1 ppsspp_libretro"
grep -q 'Generating for ARMv8' /out/ppsspp.log || { echo "ppsspp: not configured for ARMv8"; exit 1; }
grep -q 'Core/MIPS/ARM64/Arm64IRJit.cpp' /out/ppsspp.log || { echo "ppsspp: no ARM64 JIT in the build"; exit 1; }
grep -q 'ext/ffmpeg/libavcodec/atrac3plus.c' /out/ppsspp.log || { echo "ppsspp: no FFmpeg in the build"; exit 1; }
check_flag ppsspp; put build/lib/ppsspp_libretro.so ppsspp_libretro.so
readelf -d /out/ppsspp_libretro.so | grep -q 'Shared library: \[libGLESv2.so.2\]' || { echo "FAILED ppsspp: no libGLESv2"; exit 1; }
# The system files: what the core reads from RetroArch's system folder + PPSSPP/ (libretro/libretro.cpp): compat.ini
# (per-game fixes), knownfuncs.ini, langregion.ini and lang/ (the system dialogs' text), ppge_atlas (their font),
# flash0/font (the PSP's fonts, for games that draw text with them), redump.csv (game identification),
# infra-dns.json and adhoc-servers.json (network play), with PPSSPP's licence. Not the standalone emulator's UI
# (themes, its fonts and pictures, sounds, the web debugger and upload page), post-processing shaders or the VR
# compatibility list. One tar, the same for every chip: names sorted, the archive's dates and owners fixed.
python3 -I - /build/ppsspp /out/ppsspp-system.tar <<'PY'
import os, sys, tarfile
src, out = sys.argv[1], sys.argv[2]
assets = os.path.join(src, "assets")
files = {"PPSSPP/LICENSE.TXT": os.path.join(src, "LICENSE.TXT")}
for name in ("compat.ini", "knownfuncs.ini", "langregion.ini", "ppge_atlas.zim", "ppge_atlas.meta", "redump.csv",
             "infra-dns.json", "adhoc-servers.json"):
    files["PPSSPP/" + name] = os.path.join(assets, name)
for tree in ("lang", "flash0"):
    for d, _, names in os.walk(os.path.join(assets, tree)):
        for n in names:
            p = os.path.join(d, n)
            files["PPSSPP/" + os.path.relpath(p, assets)] = p
missing = sorted(a for a, p in files.items() if not os.path.isfile(p))
if missing:
    sys.exit("FAILED ppsspp-system.tar: missing " + ", ".join(missing))
epoch = int(os.environ["SOURCE_DATE_EPOCH"])
with tarfile.open(out, "w", format=tarfile.USTAR_FORMAT) as t:
    dirs = set()
    for a in files:
        while "/" in a:
            a = os.path.dirname(a)
            dirs.add(a)
    for a in sorted(dirs | set(files)):
        if a in files:
            ti = t.gettarinfo(files[a], arcname=a)
            ti.mode = 0o644
        else:
            ti = tarfile.TarInfo(a); ti.type = tarfile.DIRTYPE; ti.mode = 0o755
        ti.uid = ti.gid = 0; ti.uname = ti.gname = ""; ti.mtime = epoch
        if a in files:
            with open(files[a], "rb") as fh:
                t.addfile(ti, fh)
        else:
            t.addfile(ti)
print("ppsspp-system.tar:", len(files), "files")
PY
