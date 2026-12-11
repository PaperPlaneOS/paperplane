#!/bin/bash
# Build the Ports userland pieces Debian cannot give as they are (for PortMaster), inside throwaway arm64 Docker
# containers (the glibc SDK, set ports). One build for every aarch64 device with Ports; what differs per device is set
# at run time. The output is an install tree for the image builder (--ports-build), staged by image/ports.py and
# pinned in each chip part's "ports".
#
#   tools/build_ports.sh          # build twice, compare, write manifest/ports-build.json
#   tools/build_ports.sh once     # build once (no comparison, no manifest)
#
# What is built:
#   1. SDL2, SDL2_image, SDL2_ttf and SDL2_mixer (pins: packages/sdl2*/package.json). SDL2: KMSDRM with desktop GL
#      (as ROCKNIX's SDL2) and GLES via PaperPlane's Mesa, ALSA, evdev joysticks; no X11, Wayland, PulseAudio, PipeWire,
#      D-Bus, libudev or HIDAPI, none of which the root has. packages/sdl2/patches/*.patch apply in order; each file
#      says why. The others use only their built-in decoders, so they need nothing beyond SDL2 and the C library.
#   2. libudev-zero (packages/libudev-zero/package.json): a libudev.so.1 that needs no udev daemon, with libudev's
#      symbol versions, in the Ports-only library folder (PORTS_ONLY_LIB_DIR below; the menu puts it first on a port's
#      LD_LIBRARY_PATH). libinput, in PortMaster's Weston runtime, takes only input devices udev has initialized and
#      tagged (ID_INPUT_*); with no udev daemon on the device, systemd's libudev.so.1 reports none.
#   3. The .pyc files of the root's Python standard library (the root is read-only on the device), compiled by the
#      root's own python3.13 in a chroot, with unchecked-hash .pyc and PYTHONHASHSEED=0.
#
# Sources: SDL2's tarball is checked against the SHA-256 GitHub's release API gives; libudev-zero's against the git
# tree of its tag; the others' SHA-256 is the one recorded at the first download. Everything is unpacked and built
# only inside the containers (--rm, --network none, name pp-ports-*); nothing else is touched. Build path, time, TZ
# and locale are fixed.
#
# Output (OUT_ROOT, default work/ports-build/aarch64): a/ and b/ (the two builds), then install/ and MANIFEST.
# Environment: JOBS (default 12), OUT_ROOT, SRC_DIR (default work/src/sdl2-h700), MESA_INSTALL (default
# work/mesa-build/h700/install), GAMES_LIBS (default work/h700-libs/root), PORTS_LIBS (default
# work/h700-ports-libs/root); for a draft or a check run, also PATCH_DIR (default packages/sdl2/patches) and MANIFEST
# (default manifest/ports-build.json).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WHAT="${1:-all}"
case "$WHAT" in
  all | once) ;;
  *) echo "usage: $0 [all|once]" >&2; exit 2 ;;
esac
JOBS="${JOBS:-12}"
OUT_ROOT="${OUT_ROOT:-$ROOT/work/ports-build/aarch64}"
SRC_DIR="${SRC_DIR:-$ROOT/work/src/sdl2-h700}"
MESA_INSTALL="${MESA_INSTALL:-$ROOT/work/mesa-build/h700/install}"
GAMES_LIBS="${GAMES_LIBS:-$ROOT/work/h700-libs/root}"
PORTS_LIBS="${PORTS_LIBS:-$ROOT/work/h700-ports-libs/root}"
MANIFEST="${MANIFEST:-$ROOT/manifest/ports-build.json}"
PATCH_DIR="${PATCH_DIR:-$ROOT/packages/sdl2/patches}"

# Pins: each recipe's source (packages/<package>/package.json): name version url sha256 file tree (file: the
# source's "file", else the URL's last part; tree: its git tree pin, "-" when it has none). The tarball unpacks to
# <name>-<version>.
SOURCES=()
for pkg in sdl2 sdl2-image sdl2-ttf sdl2-mixer libudev-zero; do
  SOURCES+=("$(python3 -I -c 'import json,sys
s=json.load(open(sys.argv[1]))["source"]
print(s["name"], s["version"], s["url"], s["sha256"], s.get("file", s["url"].rsplit("/", 1)[1]), s.get("tree", "-"))' \
    "$ROOT/packages/$pkg/package.json")")
done
src_dir() { local name version _rest; read -r name version _rest <<< "${SOURCES[$1]}"; echo "$name-$version"; }
SOURCE_DATE_EPOCH=1794441600
CPU_FLAGS="-O2 -mcpu=cortex-a53"
# The Ports-only library folder (image/ports.py PORTS_ONLY_LIB_DIR): not on the loader's default path.
PORTS_ONLY_LIB_DIR=usr/lib/aarch64-linux-gnu/ports

sha256() { shasum -a 256 "$1" | cut -d' ' -f1; }

# fetch <url> <file> <sha256> <tree>: <file> holds the pinned bytes, from the download cache (tools/fetch.py: PP_DL,
# the network only for a file the cache lacks, never with PP_OFFLINE=1); with a tree ("-": none), an archive whose
# files are that git tree.
fetch() {
  if [ "$4" = - ]; then
    python3 -I "$ROOT/tools/fetch.py" get --url "$1" --out "$2" --sha256 "$3"
  else
    python3 -I "$ROOT/tools/fetch.py" get --tree "$4" --url "$1" --out "$2" --sha256 "$3"
  fi
}

# The build environment: the glibc SDK with the Ports build's packages (sdk/glibc, set ports), made offline from the
# download cache by tools/sdk.py when missing.
IMAGE="$(python3 -I "$ROOT/tools/sdk.py" tag glibc ports)"
ensure_image() { python3 -I "$ROOT/tools/sdk.py" image glibc ports >/dev/null; }

CURRENT=""
cleanup() { [ -z "$CURRENT" ] || docker stop -t 0 "$CURRENT" >/dev/null 2>&1 || true; }
trap cleanup EXIT

for need in "$MESA_INSTALL/usr/include/gbm.h" "$GAMES_LIBS/usr/lib/aarch64-linux-gnu/libc.so.6" \
  "$PORTS_LIBS/usr/bin/python3.13"; do
  [ -e "$need" ] || { echo "missing $need" >&2; exit 1; }
done
ls "$PATCH_DIR"/*.patch > /dev/null 2>&1 || { echo "no patches in $PATCH_DIR" >&2; exit 1; }
for entry in "${SOURCES[@]}"; do
  read -r name version url sum file tree <<< "$entry"
  fetch "$url" "$SRC_DIR/$file" "$sum" "$tree"
done
ensure_image

# The build, inside the container: $1 is the output folder's name (a or b).
INNER='set -euo pipefail
export LC_ALL=C TZ=UTC SOURCE_DATE_EPOCH
CFLAGS="$CPU_FLAGS -ffile-prefix-map=/build=. -fdebug-prefix-map=/build=."
export CFLAGS
mkdir -p /out/logs /stage /build
# The Mesa install (EGL, GLES, GBM headers, pkg-config files and libraries) where SDL looks for them.
cp -a /mesa/usr/. /usr/
cd /build
for t in /src/*.tar.gz; do tar -xzf "$t"; done
common="--prefix=/usr --libdir=/usr/lib/aarch64-linux-gnu --disable-static --disable-dependency-tracking"
cd "/build/$SDL2_DIR"
for p in /patches/*.patch; do patch -p1 -s --no-backup-if-mismatch < "$p"; echo "patched: ${p##*/}"; done
# alsa-lib 1.2.14 declares snd_pcm_info_free void; SDL 2.32.10 keeps it as int (*)(...) in its table of
# ALSA functions, which GCC 14 refuses. The value is never used (SDL_alsa_audio.c), so the warning is not
# made an error for SDL2.
CFLAGS="$CFLAGS -Wno-error=incompatible-pointer-types" ./configure $common --disable-rpath --disable-werror \
  --enable-video-kmsdrm --disable-kmsdrm-shared --enable-video-opengles --enable-video-opengles2 \
  --disable-video-opengles1 --enable-video-opengl --disable-video-vulkan --disable-video-x11 \
  --disable-video-wayland --disable-libdecor --disable-video-rpi --disable-video-vivante \
  --disable-video-directfb --enable-alsa --disable-alsa-shared --disable-alsatest --disable-oss --disable-jack \
  --disable-esd --disable-pipewire --disable-pulseaudio --disable-arts --disable-nas --disable-sndio \
  --disable-fusionsound --disable-libsamplerate --disable-libudev --disable-dbus --disable-ime --disable-ibus \
  --disable-fcitx --disable-hidapi --disable-hidapi-libusb --disable-hidapi-joystick > /out/logs/sdl2-configure.txt 2>&1
grep -E "^ *(Video drivers|Audio drivers|Input drivers|Enable virtual joystick|Using libudev|Using dbus|Using ime|Using ibus|Using fcitx)" \
  /out/logs/sdl2-configure.txt || true
make -j"$JOBS" > /out/logs/sdl2-make.txt 2>&1
make install DESTDIR=/stage > /out/logs/sdl2-install.txt 2>&1
make install > /dev/null 2>&1
cd "/build/$IMAGE_DIR"
./configure $common --disable-sdltest --disable-tests --disable-installed-tests --enable-stb-image \
  --disable-avif --disable-jxl --disable-tif --disable-webp --disable-jpg-shared --disable-png-shared \
  > /out/logs/image-configure.txt 2>&1
make -j"$JOBS" > /out/logs/image-make.txt 2>&1
make install DESTDIR=/stage > /out/logs/image-install.txt 2>&1
cd "/build/$TTF_DIR"
./configure $common --disable-sdltest --disable-freetypetest --enable-freetype-builtin --disable-harfbuzz \
  > /out/logs/ttf-configure.txt 2>&1
make -j"$JOBS" > /out/logs/ttf-make.txt 2>&1
make install DESTDIR=/stage > /out/logs/ttf-install.txt 2>&1
cd "/build/$MIXER_DIR"
./configure $common --disable-sdltest $MIXER_OPTS > /out/logs/mixer-configure.txt 2>&1
make -j"$JOBS" > /out/logs/mixer-make.txt 2>&1
make install DESTDIR=/stage > /out/logs/mixer-install.txt 2>&1
# Only the run-time files: each library and the link its soname names; stripped.
lib=usr/lib/aarch64-linux-gnu
mkdir -p "/out/install/$lib"
for so in /stage/$lib/libSDL2*.so.*; do
  [ -L "$so" ] && continue
  soname=$(readelf -dW "$so" | sed -n "s/.*(SONAME).*\[\(.*\)\]/\1/p")
  cp "$so" "/out/install/$lib/"
  strip --strip-unneeded "/out/install/$lib/$(basename "$so")"
  chmod 0644 "/out/install/$lib/$(basename "$so")"
  ln -s "$(basename "$so")" "/out/install/$lib/$soname"
done
# libudev-zero: the Makefile builds the shared library alone; libudev.sym gives it the symbol versions of libudev
# (LIBUDEV_183 and later), which programs linked against systemd libudev ask for. The file is its soname, so no link.
cd "/build/$UDEV_DIR"
make libudev.so.1 PREFIX=/usr CC=gcc "CFLAGS=$CFLAGS" "LDFLAGS=-Wl,--version-script,libudev.sym" \
  > /out/logs/udev-make.txt 2>&1
readelf -VW libudev.so.1 | grep -q "Name: LIBUDEV_183" || { echo "libudev.so.1 has no LIBUDEV_183 version"; exit 1; }
mkdir -p "/out/install/$PORTS_ONLY_LIB_DIR"
cp libudev.so.1 "/out/install/$PORTS_ONLY_LIB_DIR/libudev.so.1"
strip --strip-unneeded "/out/install/$PORTS_ONLY_LIB_DIR/libudev.so.1"
chmod 0644 "/out/install/$PORTS_ONLY_LIB_DIR/libudev.so.1"
# The .pyc files: the root s own Python, in a root of the two library trees only.
mkdir -p /r
cp -a /games/. /r/
cp -a /ports/. /r/
PYTHONHASHSEED=0 SOURCE_DATE_EPOCH="$SOURCE_DATE_EPOCH" chroot /r /usr/bin/python3.13 -I -m compileall -q \
  --invalidation-mode unchecked-hash /usr/lib/python3.13 > /out/logs/compileall.txt 2>&1 || {
  echo "compileall failed:"; cat /out/logs/compileall.txt; exit 1; }
cd /r
find usr/lib/python3.13 -name "*.pyc" | sort | while read -r f; do
  mkdir -p "/out/install/$(dirname "$f")"
  cp "$f" "/out/install/$f"
  chmod 0644 "/out/install/$f"
done
cd /out/install
find . \( -type f -o -type l \) | sort | while read -r f; do
  if [ -L "$f" ]; then echo "link ${f#./} -> $(readlink "$f")"; else echo "file ${f#./} $(stat -c %a "$f") $(stat -c %s "$f") $(sha256sum "$f" | cut -d" " -f1)"; fi
done > /out/files.txt
echo "install: $(grep -c "^file" /out/files.txt) files, $(grep -c "^link" /out/files.txt) links"
for so in /out/install/usr/lib/aarch64-linux-gnu/libSDL2*.so.* "/out/install/$PORTS_ONLY_LIB_DIR/libudev.so.1"; do
  [ -L "$so" ] || echo "$(basename "$so"): $(readelf -dW "$so" | sed -n "s/.*(NEEDED).*\[\(.*\)\]/\1/p" | tr "\n" " ")"
done
dpkg-query -W -f "\${Package} \${Version}\n" > /out/packages.txt'

# The SDL2_mixer options: only its built-in decoders.
MIXER_OPTS="--enable-music-wave --enable-music-ogg --enable-music-ogg-stb --disable-music-ogg-tremor \
--disable-music-ogg-vorbis --enable-music-flac --enable-music-flac-drflac --disable-music-flac-libflac \
--enable-music-mp3 --enable-music-mp3-minimp3 --disable-music-mp3-mpg123 --disable-music-mod \
--disable-music-mod-modplug --disable-music-mod-xmp --disable-music-midi --disable-music-opus \
--disable-music-gme --disable-music-wavpack --disable-music-cmd"

build_one() {
  local label="$1"
  rm -rf "$OUT_ROOT/$label"
  mkdir -p "$OUT_ROOT/$label"
  CURRENT="pp-ports-$label-$$"
  docker run --rm -i --name "$CURRENT" --pull=never --platform linux/arm64 --network none \
    -v "$SRC_DIR:/src:ro" -v "$MESA_INSTALL:/mesa:ro" -v "$GAMES_LIBS:/games:ro" -v "$PORTS_LIBS:/ports:ro" \
    -v "$PATCH_DIR:/patches:ro" -v "$OUT_ROOT/$label:/out" -e JOBS="$JOBS" -e CPU_FLAGS="$CPU_FLAGS" -e SOURCE_DATE_EPOCH="$SOURCE_DATE_EPOCH" \
    -e MIXER_OPTS="$MIXER_OPTS" -e SDL2_DIR="$(src_dir 0)" -e IMAGE_DIR="$(src_dir 1)" -e TTF_DIR="$(src_dir 2)" \
    -e MIXER_DIR="$(src_dir 3)" -e UDEV_DIR="$(src_dir 4)" -e PORTS_ONLY_LIB_DIR="$PORTS_ONLY_LIB_DIR" "$IMAGE" \
    bash -c "$INNER" | tee "$OUT_ROOT/$label/build.txt"
  CURRENT=""
}

echo "== build a"
build_one a
if [ "$WHAT" = once ]; then
  exit 0
fi
echo "== build b"
build_one b
if cmp -s "$OUT_ROOT/a/files.txt" "$OUT_ROOT/b/files.txt"; then IDENTICAL=true; else IDENTICAL=false; fi
echo "second build identical: $IDENTICAL"
rm -rf "$OUT_ROOT/install"
cp -a "$OUT_ROOT/a/install" "$OUT_ROOT/install"

python3 -I - "$MANIFEST" "$OUT_ROOT" "$IDENTICAL" "$IMAGE" "$PATCH_DIR" "$ROOT" "${SOURCES[@]}" <<'HOSTPY'
import hashlib, json, os, sys
manifest, out, identical, image, patch_dir, root = sys.argv[1:7]
sources = [s.split() for s in sys.argv[7:]]
patches = [{"path": "packages/sdl2/patches/" + name,
            "sha256": hashlib.sha256(open(os.path.join(patch_dir, name), "rb").read()).hexdigest()}
           for name in sorted(os.listdir(patch_dir)) if name.endswith(".patch")]
tree = os.path.join(out, "install")
files, links = [], []
for base, dirs, names in os.walk(tree):
    dirs.sort()
    for name in sorted(names + [d for d in dirs if os.path.islink(os.path.join(base, d))]):
        full = os.path.join(base, name)
        rel = os.path.relpath(full, tree)
        if os.path.islink(full):
            links.append({"path": rel, "target": os.readlink(full)})
        else:
            data = open(full, "rb").read()
            files.append({"path": rel, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                          "mode": oct(os.stat(full).st_mode & 0o777)})
differ = []
if identical != "true":
    a = set(open(os.path.join(out, "a", "files.txt")).read().splitlines())
    b = set(open(os.path.join(out, "b", "files.txt")).read().splitlines())
    differ = sorted(a ^ b)[:40]
record = {
    "note": "The Ports build tree of every aarch64 device with Ports (tools/build_ports.sh): SDL2 (desktop OpenGL and OpenGL ES) and "
            "its three satellite libraries built against PaperPlane's Mesa with built-in decoders only, libudev-zero's "
            "libudev.so.1 in the Ports-only library folder (usr/lib/aarch64-linux-gnu/ports), and Python's .pyc files "
            "for the Ports library tree (packages/debian-sets/ports-libs.json). Staged by image/ports.py when the "
            "frontend asks for Ports. Written by the script from the build "
            "on the host.",
    "sources": [dict({"name": n, "version": v, "url": u, "sha256": s}, **({"tree": t} if t != "-" else {}))
                for n, v, u, s, _file, t in sources],
    "sdl2_patches": patches,
    "container": image,
    "container_debs": {"sets": ["sdk/glibc/base.json", "sdk/glibc/sets/ports.json"],
                       "sha256": [hashlib.sha256(open(os.path.join(root, p), "rb").read()).hexdigest()
                                  for p in ("sdk/glibc/base.json", "sdk/glibc/sets/ports.json")]},
    "packages_file": "work/ports-build/aarch64/a/packages.txt (the container's Debian packages)",
    "install": {"files": files, "links": links,
                "bytes": sum(f["size"] for f in files)},
    "second_build": {"identical": identical == "true", "differences": differ},
}
with open(manifest, "w") as fh:
    json.dump(record, fh, indent=1)
    fh.write("\n")
print(f"manifest: {len(files)} files, {len(links)} links, {record['install']['bytes']} bytes")
HOSTPY
# The install tree's hashes go to its lock (locks/manifest/ports-build.json), when MANIFEST is the repository's.
python3 -I "$ROOT/tools/locks.py" split "$MANIFEST"
