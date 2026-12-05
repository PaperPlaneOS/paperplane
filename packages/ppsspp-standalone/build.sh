# Standalone PPSSPP (PPSSPPSDL) on SDL3, for one chip (tools/pkg.py: ppsspp-standalone:rk3326,
# ppsspp-standalone:h700): packages/ppsspp-standalone/package.json. The helpers (unpack, sub, run, check_flag, mesa)
# are packages/libretro/core.sh's. Output in /out: ppsspp-standalone.tar, and the logs (sdl3.log, ppsspp.log,
# patch.log) and elf.txt beside it.
. /in/packages/libretro/core.sh
P=/in/packages/ppsspp-standalone
mesa ppsspp-standalone
CCF="$CPU -mno-outline-atomics"

# PaperPlane's series (patches/, one numbered series, each file named for its project after its number): the project's
# patches, in number order, to the current folder; any offset, fuzz or reject stops the build.
patches() { # project: sdl3 or ppsspp
  for p in "$P"/patches/[0-9][0-9][0-9][0-9]-"$1"-*.patch; do
    patch -p1 < "$p" >> /out/patch.log 2>&1 || { cat /out/patch.log; echo "FAILED patch $p"; exit 1; }
  done
  if grep -qiE 'fuzz|offset|reject|fail' /out/patch.log; then cat /out/patch.log; echo "FAILED patch"; exit 1; fi
}
: > /out/patch.log

# SDL3, static: KMSDRM with OpenGL ES (EGL and GLES opened at run time), ALSA, evdev joysticks without udev; no X11,
# Wayland, Vulkan, udev, D-Bus, HIDAPI, camera or offscreen driver, as the image's SDL2. Installed into the build's /usr
# for PPSSPP's CMake (SDL3Config).
unpack sdl3 'SDL3-3.4.22.tar.gz'
cd /build/sdl3
patches sdl3
run sdl3 sh -c "cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/usr \
    -DCMAKE_INSTALL_LIBDIR=lib/aarch64-linux-gnu -DCMAKE_C_FLAGS='$CCF -fPIC' -DCMAKE_VERBOSE_MAKEFILE=ON \
    -DSDL_SHARED=OFF -DSDL_STATIC=ON -DSDL_TEST_LIBRARY=OFF -DSDL_TESTS=OFF -DSDL_EXAMPLES=OFF \
    -DSDL_KMSDRM=ON -DSDL_KMSDRM_SHARED=OFF -DSDL_OPENGL=OFF -DSDL_OPENGLES=ON -DSDL_VULKAN=OFF -DSDL_GPU=OFF \
    -DSDL_RENDER_GPU=OFF -DSDL_RENDER_VULKAN=OFF -DSDL_X11=OFF -DSDL_WAYLAND=OFF -DSDL_ALSA=ON -DSDL_ALSA_SHARED=OFF \
    -DSDL_PULSEAUDIO=OFF -DSDL_PIPEWIRE=OFF -DSDL_JACK=OFF -DSDL_SNDIO=OFF -DSDL_OSS=OFF -DSDL_LIBUDEV=OFF \
    -DSDL_DBUS=OFF -DSDL_IBUS=OFF -DSDL_HIDAPI=OFF -DSDL_CAMERA=OFF -DSDL_RPI=OFF -DSDL_VIVANTE=OFF \
    -DSDL_OFFSCREEN=OFF -DSDL_DUMMYVIDEO=OFF -DSDL_LIBURING=OFF -DSDL_OPENVR=OFF -DSDL_UNIX_CONSOLE_BUILD=ON \
  && cmake --build build -j$J && cmake --install build"
check_flag sdl3

# PPSSPP: the pinned commit and the submodules the standalone build uses, each at its path (package.json's sources).
unpack ppsspp 'ppsspp-*.tar.gz'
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
sub ppsspp 'ppsspp_nanosvg-*.tar.gz' ext/nanosvg
# Headers only: Common/VR's OpenXR and Core/Util/PortManager.h's miniupnpc (UPnP off), nothing of either linked.
sub ppsspp 'ppsspp_openxr_sdk-*.tar.gz' ext/OpenXR-SDK
sub ppsspp 'ppsspp_miniupnp-*.tar.gz' ext/miniupnp
cd /build/ppsspp
[ -f SDL/SDLMain.cpp ] && [ -f ext/ffmpeg-build/CMakeLists.txt ] || { echo "FAILED ppsspp: not PPSSPP's tree"; exit 1; }
patches ppsspp
# The libretro core's version (packages/libretro-ppsspp/build.sh): git describe at the pinned commit.
VERSION=v1.20.4-5649-gad7d2994
sed -i "s/^set(GIT_VERSION \"unknown\")/set(GIT_VERSION \"$VERSION\")/" git-version.cmake
grep -q "\"$VERSION\"" git-version.cmake || { echo "FAILED ppsspp: version"; exit 1; }
# The SDL program on SDL3 (KMSDRM, GLES, no EGL of its own: SDL's), USING_FBDEV as knulli, ROCKNIX and ArkOS build it
# for KMSDRM (a fullscreen window, never a resizable one), no Vulkan (Panfrost has none for the Mali-G31), the ARM64
# JIT, FFmpeg from PPSSPP's copy (built by its CMake with nothing GPL enabled), every other library its bundled copy.
# The shared assets from the libretro core's system files (patch 0004; the menu's packer puts them there). GLESv2 and
# EGL named on the link line, as for the core.
run ppsspp sh -c "cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DLIBRETRO=OFF -DUSING_GLES2=ON -DUSING_EGL=OFF \
    -DUSING_FBDEV=ON -DVULKAN=OFF -DUSING_X11_VULKAN=OFF -DUSE_WAYLAND_WSI=OFF -DUSE_VULKAN_DISPLAY_KHR=OFF \
    -DUSE_FFMPEG=ON -DUSE_SYSTEM_FFMPEG=OFF -DUSE_DISCORD=OFF -DUSE_MINIUPNPC=OFF -DUNITTEST=OFF -DHEADLESS=OFF \
    -DSIMULATOR=OFF -DUSING_QT_UI=OFF -DBUILD_SHARED_LIBS=OFF -DANDROID=OFF -DWIN32=OFF -DAPPLE=OFF \
    -DUSE_SYSTEM_ZSTD=OFF -DUSE_SYSTEM_LIBPNG=OFF -DCMAKE_DISABLE_FIND_PACKAGE_ZLIB=ON \
    -DCMAKE_DISABLE_FIND_PACKAGE_X11=ON -DCMAKE_DISABLE_FIND_PACKAGE_Fontconfig=ON -DPP_NO_SDL3_TTF=ON \
    -DPP_ASSETS_DIR=/frontend/paperplane/system/PPSSPP/ \
    -DCMAKE_C_COMPILER=gcc -DCMAKE_CXX_COMPILER=g++ -DCMAKE_CXX_STANDARD_LIBRARIES='-lGLESv2 -lEGL' \
    -DCMAKE_C_FLAGS='$CCF' -DCMAKE_CXX_FLAGS='$CCF' -DCMAKE_ASM_FLAGS='$CCF' \
  && make -C build -j$J VERBOSE=1 PPSSPPSDL"
grep -q 'Generating for ARMv8' /out/ppsspp.log || { echo "ppsspp: not configured for ARMv8"; exit 1; }
grep -q 'Core/MIPS/ARM64/Arm64IRJit.cpp' /out/ppsspp.log || { echo "ppsspp: no ARM64 JIT in the build"; exit 1; }
grep -q 'ext/ffmpeg/libavcodec/atrac3plus.c' /out/ppsspp.log || { echo "ppsspp: no FFmpeg in the build"; exit 1; }
grep -q 'SDL/SDLMain.cpp' /out/ppsspp.log || { echo "ppsspp: not the SDL program"; exit 1; }
check_flag ppsspp
mkdir -p /build/pkg
cp build/PPSSPPSDL /build/pkg/PPSSPPSDL
strip -s /build/pkg/PPSSPPSDL
readelf -d /build/pkg/PPSSPPSDL > /out/elf.txt
grep -q 'Shared library: \[libGLESv2.so.2\]' /out/elf.txt || { echo "FAILED ppsspp: no libGLESv2"; exit 1; }
! grep -q 'libSDL' /out/elf.txt || { echo "FAILED ppsspp: SDL is not linked in"; exit 1; }
printf 'PPSSPPSDL: '; awk '/NEEDED/{printf "%s ", $5}' /out/elf.txt; echo

# The tar, the same layout for every chip: PPSSPPSDL, assets/ and the licences. assets/ without what the libretro
# core's system files have (packages/libretro-ppsspp/build.sh, read from PP_ASSETS_DIR), the web debugger and upload
# page, the VR compatibility list and PPSSPP's controller database (the device's pad is SDL_GAMECONTROLLERCONFIG_FILE's,
# as ROCKNIX and Batocera leave PPSSPP's out). Names sorted, dates and owners fixed.
python3 -I - /build/ppsspp /build/sdl3 /build/pkg/PPSSPPSDL /out/ppsspp-standalone.tar <<'PY'
import os, sys, tarfile
src, sdl, program, out = sys.argv[1:5]
assets = os.path.join(src, "assets")
shared = {"compat.ini", "knownfuncs.ini", "langregion.ini", "ppge_atlas.zim", "ppge_atlas.meta", "redump.csv",
          "infra-dns.json", "adhoc-servers.json", "lang", "flash0"}
left_out = shared | {"debugger", "upload", "compatvr.ini", "gamecontrollerdb.txt"}
missing = sorted(n for n in shared if not os.path.exists(os.path.join(assets, n)))
if missing:
    sys.exit("FAILED ppsspp-standalone.tar: the shared files moved: " + ", ".join(missing))
files = {"PPSSPPSDL": program, "LICENSE.TXT": os.path.join(src, "LICENSE.TXT"),
         "LICENSE-SDL3.txt": os.path.join(sdl, "LICENSE.txt"),
         "LICENSE-nanosvg.txt": os.path.join(src, "ext", "nanosvg", "LICENSE.txt")}
for d, dirs, names in os.walk(assets):
    if d == assets:
        dirs[:] = [x for x in dirs if x not in left_out]
        names = [x for x in names if x not in left_out]
    for n in names:
        p = os.path.join(d, n)
        files["assets/" + os.path.relpath(p, assets)] = p
epoch = int(os.environ["SOURCE_DATE_EPOCH"])
dirs = set()
for a in files:
    while "/" in a:
        a = os.path.dirname(a)
        dirs.add(a)
with tarfile.open(out, "w", format=tarfile.USTAR_FORMAT) as t:
    for a in sorted(dirs | set(files)):
        if a in files:
            ti = t.gettarinfo(files[a], arcname=a)
            ti.mode = 0o755 if a == "PPSSPPSDL" else 0o644
        else:
            ti = tarfile.TarInfo(a); ti.type = tarfile.DIRTYPE; ti.mode = 0o755
        ti.uid = ti.gid = 0; ti.uname = ti.gname = ""; ti.mtime = epoch
        if a in files:
            with open(files[a], "rb") as fh:
                t.addfile(ti, fh)
        else:
            t.addfile(ti)
print("ppsspp-standalone.tar:", len(files), "files")
PY
