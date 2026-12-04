# PPSSPP, the libretro core ppsspp_libretro.so and its system files ppsspp-system.tar, for one chip (tools/pkg.py:
# libretro-ppsspp:rk3326, libretro-ppsspp:h700): packages/libretro-ppsspp/package.json. The helpers (run, check_flag,
# put, mesa) are packages/libretro/core.sh's.
. /in/packages/libretro/core.sh
mesa ppsspp
# The release's .tar.xz: the SDK has no xz, so Python's tarfile unpacks it.
rm -rf /build/ppsspp && mkdir -p /build/ppsspp
python3 -I -c 'import sys, tarfile
with tarfile.open(sys.argv[1]) as t:
    t.extractall(sys.argv[2], filter="data")' /dl/ppsspp-1.20.4.tar.xz /build/ppsspp.x
mv /build/ppsspp.x/ppsspp-1.20.4/* /build/ppsspp.x/ppsspp-1.20.4/.[!.]* /build/ppsspp/ 2>/dev/null || true
rm -rf /build/ppsspp.x
cd /build/ppsspp
[ -f libretro/libretro.cpp ] && [ -f ffmpeg/configure ] || { echo "FAILED ppsspp: not the release's tree"; exit 1; }
# Every chip: PaperPlane's patches (packages/libretro-ppsspp/patches, each says why), in number order, applied exactly:
# any offset, fuzz or reject in ppsspp-patch.log stops the build.
for p in /in/packages/libretro-ppsspp/patches/[0-9][0-9][0-9][0-9]-*.patch; do
  patch -p1 < "$p" >> /out/ppsspp-patch.log 2>&1 || { cat /out/ppsspp-patch.log; echo "FAILED ppsspp: patch $p"; exit 1; }
done
if grep -qiE 'fuzz|offset|reject|fail' /out/ppsspp-patch.log; then
  cat /out/ppsspp-patch.log; echo "FAILED ppsspp: patch"; exit 1; fi
# Both builds with the chip's flag in the compiler's name (so every compile line has it, assembler files too) and
# -mno-outline-atomics: atomics inline, as the A35 and the A53 have no LSE (ROCKNIX's ppsspp-lr patch 005 does the same).
CCF="$CPU -mno-outline-atomics"
# ffmpeg from its source in the release (PPSSPP's ffmpeg 3.0.2), into ffmpeg/linux/aarch64, where PPSSPP's CMake looks
# (USE_SYSTEM_FFMPEG off): ffmpeg/linux_arm64.sh's configuration (its decoders, demuxers, parsers, its frame-dump
# encoders and muxer), built natively, without zlib (no zlib on the roots; nothing configured needs it). GCC 14 makes
# three old warnings errors in C; -Wno-error= gives the warnings ffmpeg 3.0 was written against.
cd ffmpeg
run ppsspp-ffmpeg sh -c "./configure --target-os=linux --prefix=/build/ppsspp/ffmpeg/linux/aarch64 --arch=aarch64 \
    --cc='gcc $CCF' --extra-libs=-lgcc \
    --extra-cflags='-O3 -fasm -Wno-psabi -fno-short-enums -fno-strict-aliasing -finline-limit=300 \
-Wno-error=incompatible-pointer-types -Wno-error=int-conversion -Wno-error=implicit-function-declaration' \
    --disable-shared --enable-static --disable-zlib --enable-pic --disable-everything \
    --disable-avdevice --disable-filters --disable-programs --disable-network --disable-avfilter --disable-postproc \
    --disable-encoders --disable-protocols --disable-hwaccels --disable-doc \
    --enable-decoder=h264 --enable-decoder=mpeg4 --enable-decoder=mpeg2video --enable-decoder=mjpeg --enable-decoder=mjpegb \
    --enable-decoder=aac --enable-decoder=aac_latm --enable-decoder=atrac3 --enable-decoder=atrac3p --enable-decoder=mp3 \
    --enable-decoder=pcm_s16le --enable-decoder=pcm_s8 \
    --enable-demuxer=h264 --enable-demuxer=m4v --enable-demuxer=mpegvideo --enable-demuxer=mpegps --enable-demuxer=mp3 \
    --enable-demuxer=avi --enable-demuxer=aac --enable-demuxer=pmp --enable-demuxer=oma --enable-demuxer=pcm_s16le \
    --enable-demuxer=pcm_s8 --enable-demuxer=wav \
    --enable-encoder=huffyuv --enable-encoder=ffv1 --enable-encoder=mjpeg --enable-encoder=pcm_s16le --enable-muxer=avi \
    --enable-parser=h264 --enable-parser=mpeg4video --enable-parser=mpegaudio --enable-parser=mpegvideo \
    --enable-parser=aac --enable-parser=aac_latm \
  && make -j$J V=1 && make install V=1"
check_flag ppsspp-ffmpeg
cd /build/ppsspp
# The libretro core: GLES through RetroArch's context (no EGL of its own), no Vulkan (Panfrost has none for the
# Mali-G31), the ARM64 JIT (PPSSPP's own on aarch64), ffmpeg as built above; every other library its bundled copy.
run ppsspp sh -c "cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DLIBRETRO=ON -DUSING_GLES2=ON -DUSING_EGL=OFF \
    -DUSING_FBDEV=OFF -DVULKAN=OFF -DUSING_X11_VULKAN=OFF -DUSE_WAYLAND_WSI=OFF -DUSE_VULKAN_DISPLAY_KHR=OFF \
    -DUSE_FFMPEG=ON -DUSE_SYSTEM_FFMPEG=OFF -DUSE_DISCORD=OFF -DUSE_MINIUPNPC=OFF -DUNITTEST=OFF -DHEADLESS=OFF \
    -DSIMULATOR=OFF -DUSING_QT_UI=OFF -DBUILD_SHARED_LIBS=OFF -DANDROID=OFF -DWIN32=OFF -DAPPLE=OFF \
    -DCMAKE_C_COMPILER=gcc -DCMAKE_CXX_COMPILER=g++ \
    -DCMAKE_C_FLAGS='$CCF' -DCMAKE_CXX_FLAGS='$CCF' -DCMAKE_ASM_FLAGS='$CCF' \
  && make -C build -j$J VERBOSE=1 ppsspp_libretro"
grep -q 'Generating for ARMv8' /out/ppsspp.log || { echo "ppsspp: not configured for ARMv8"; exit 1; }
grep -q 'Core/MIPS/ARM64/Arm64Jit.cpp' /out/ppsspp.log || { echo "ppsspp: no ARM64 JIT in the build"; exit 1; }
check_flag ppsspp; put build/lib/ppsspp_libretro.so ppsspp_libretro.so
# The system files: what the core reads from RetroArch's system folder + PPSSPP/ (libretro/libretro.cpp): compat.ini
# (per-game fixes), knownfuncs.ini, langregion.ini and lang/ (the system dialogs' text), ppge_atlas (their font),
# flash0/font (the PSP's fonts, for games that draw text with them), vfpu/ (the VFPU's tables), redump.csv (game
# identification), infra-dns.json and adhoc-servers.json (network play), with PPSSPP's licence. Not the standalone
# emulator's UI (themes, its fonts and pictures, sounds, the web debugger and upload page) or post-processing shaders.
# One tar, the same for every chip: names sorted, the archive's dates and owners fixed.
python3 -I - /build/ppsspp /out/ppsspp-system.tar <<'PY'
import os, sys, tarfile
src, out = sys.argv[1], sys.argv[2]
assets = os.path.join(src, "assets")
files = {"PPSSPP/LICENSE.TXT": os.path.join(src, "LICENSE.TXT")}
for name in ("compat.ini", "knownfuncs.ini", "langregion.ini", "ppge_atlas.zim", "ppge_atlas.meta", "redump.csv",
             "infra-dns.json", "adhoc-servers.json"):
    files["PPSSPP/" + name] = os.path.join(assets, name)
for tree in ("lang", "flash0", "vfpu"):
    for d, _, names in os.walk(os.path.join(assets, tree)):
        for n in names:
            p = os.path.join(d, n)
            files["PPSSPP/" + os.path.relpath(p, assets)] = p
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
