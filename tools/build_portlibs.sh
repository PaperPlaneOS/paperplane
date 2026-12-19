#!/bin/bash
# Build the Ports libraries no Debian package gives as they are, inside throwaway arm64 Docker containers (the glibc
# SDK, set portlibs). The output is an install tree for the image builder (image/ports.py, --ports-extra).
#
#   tools/build_portlibs.sh          # verify the sources, build twice (at once), compare, write the manifest
#   tools/build_portlibs.sh once     # verify, build once (no comparison, no manifest)
#
# Each is built from its Debian source package with Debian's patches:
#   1. libjpeg-turbo 2.1.5 with the libjpeg 8 interface (libjpeg.so.8, which no Debian release has);
#   2. FluidSynth 2.4.4 without Debian's optional parts, so it needs only GLib, libsndfile and ALSA;
#   3. FFmpeg 4.3.9 (Debian 11's last: libavcodec.so.58 and its companions), its own codecs only, LGPL.
# Each tarball must match Debian's signed Sources index (InRelease checked with sqv against pinned fingerprints) and
# the pins. Downloads are untrusted until checked and are read only inside containers (--rm, --network none, names
# pp-h700-portlibs-*); nothing else is touched. Build path, time, TZ and locale are fixed.
#
# Output (OUT_ROOT, default work/portlibs-build/h700): verify/, a/ and b/ (the two builds), then install/ and
# manifest/portlibs-build.json.
# Environment: JOBS (default 6 per build), OUT_ROOT, SRC_DIR (default work/src/portlibs-h700), MANIFEST (default
# manifest/portlibs-build.json: the index pins are read from it and the record is written back to it).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WHAT="${1:-all}"
case "$WHAT" in
  all | once) ;;
  *) echo "usage: $0 [all|once]" >&2; exit 2 ;;
esac
JOBS="${JOBS:-6}"
OUT_ROOT="${OUT_ROOT:-$ROOT/work/portlibs-build/h700}"
SRC_DIR="${SRC_DIR:-$ROOT/work/src/portlibs-h700}"
MANIFEST="${MANIFEST:-$ROOT/manifest/portlibs-build.json}"
SNAP="https://snapshot.debian.org/archive"
SNAPSHOT="$(python3 -I "$ROOT/tools/sdk.py" get glibc snapshot)"
SOURCE_DATE_EPOCH=1794441600
CPU_FLAGS="-O2 -mcpu=cortex-a53"

# Suites: archive suite keyrings fingerprints (comma lists). The fingerprints are those sqv reported for each
# InRelease at the snapshot, from keyrings of the container's debian-archive-keyring 2025.1.
SUITES=(
  "debian trixie debian-archive-trixie-automatic.pgp,debian-archive-trixie-stable.pgp 04B54C3CDCA79751B16BC6B5225629DF75B188BD,41587F7DB8C774BCCF131416762F67A0B2C39DE4"
  "debian-security bullseye-security debian-archive-bullseye-security-automatic.pgp,debian-archive-bookworm-security-automatic.pgp,debian-archive-trixie-security-automatic.pgp 05AB90340C0C5E797F44A8C8254CF3B5AEC0A8F0,AC530D520F2F3269F5E98313A48449044AAD5C5D"
)
# Sources: name suite version directory orig-file orig-sha256 debian-file debian-sha256.
SOURCES=(
  "libjpeg-turbo trixie 1:2.1.5-4 pool/main/libj/libjpeg-turbo libjpeg-turbo_2.1.5.orig.tar.gz 254f3642b04e309fee775123133c6464181addc150499561020312ec61c1bf7c libjpeg-turbo_2.1.5-4.debian.tar.xz 739e7dc22904dccdc5ab105de57a6e4c1515c0e841e68226e6410ff4976e0e91"
  "fluidsynth trixie 2.4.4+dfsg-1+deb13u3 pool/main/f/fluidsynth fluidsynth_2.4.4+dfsg.orig.tar.xz f2521f3c5107340e9f652d29f632a98c1f2d1a6e1736dfa0e6cfe2cc76125636 fluidsynth_2.4.4+dfsg-1+deb13u3.debian.tar.xz eca6ad0ba47ae5e68bee8f4d468e914b42a7e40294b883ebf2c7fa92e6f45814"
  "ffmpeg bullseye-security 7:4.3.9-0+deb11u2 pool/updates/main/f/ffmpeg ffmpeg_4.3.9.orig.tar.xz 9e2a718f3956fa87a7dbc73e647d74171bf23b8964b6478d868b9aa623d03374 ffmpeg_4.3.9-0+deb11u2.debian.tar.xz 0fcf6ba4809d5b067bb5625a04379cd4c747da3e6b01a830b5860d338bbecc55"
)

sha256() { shasum -a 256 "$1" | cut -d' ' -f1; }
VERIFY_IMAGE="$(python3 -I "$ROOT/tools/sdk.py" image glibc games)"
IMAGE="$(python3 -I "$ROOT/tools/sdk.py" image glibc portlibs)"

CURRENT=()
cleanup() { local c; for c in ${CURRENT[@]+"${CURRENT[@]}"}; do docker stop -t 0 "$c" >/dev/null 2>&1 || true; done; }
trap cleanup EXIT

# get <url> <file> [sha256]: <file> from the download cache (tools/fetch.py: PP_DL; the network only for a file
# the cache lacks, never with PP_OFFLINE=1). An index file's hash is the manifest's (the last build's record of
# the snapshot's InRelease and Sources.xz); a suite with none is fetched and checked against the signature below.
get() {
  mkdir -p "$(dirname "$2")"
  python3 -I "$ROOT/tools/fetch.py" get --url "$1" --out "$2" ${3:+--sha256 "$3"}
}
index_sha() {
  python3 -I -c 'import json, sys
print(json.load(open(sys.argv[1])).get("indexes", {}).get(sys.argv[2], {}).get(sys.argv[3], ""))' "$MANIFEST" "$1" "$2"
}
for entry in "${SUITES[@]}"; do
  read -r archive suite _k _f <<< "$entry"
  get "$SNAP/$archive/$SNAPSHOT/dists/$suite/InRelease" "$SRC_DIR/index/$suite/InRelease" \
    "$(index_sha "$suite" inrelease_sha256)"
  get "$SNAP/$archive/$SNAPSHOT/dists/$suite/main/source/Sources.xz" "$SRC_DIR/index/$suite/main-source-Sources.xz" \
    "$(index_sha "$suite" sources_xz_sha256)"
done
for entry in "${SOURCES[@]}"; do
  read -r name suite version dir orig orig_sha deb deb_sha <<< "$entry"
  archive=debian; [ "${suite%-security}" != "$suite" ] && archive=debian-security
  for pair in "$orig:$orig_sha" "$deb:$deb_sha"; do
    file="${pair%%:*}" want="${pair##*:}"
    get "$SNAP/$archive/$SNAPSHOT/$dir/$file" "$SRC_DIR/files/$file" "$want"
  done
done

# 1. The sources against the signed indexes.
mkdir -p "$OUT_ROOT/verify"
C="pp-h700-portlibs-verify-$$"; CURRENT=("$C")
printf '%s\n' "${SUITES[@]}" > "$OUT_ROOT/verify/suites.txt"
printf '%s\n' "${SOURCES[@]}" > "$OUT_ROOT/verify/sources.txt"
docker run --rm -i --name "$C" --pull=never --platform linux/arm64 --network none \
  -v "$SRC_DIR:/src:ro" -v "$OUT_ROOT/verify:/out" -e LC_ALL=C.UTF-8 "$VERIFY_IMAGE" bash -s <<'INNER' | tee "$OUT_ROOT/verify/verify.log"
set -euo pipefail
while read -r archive suite keyrings fingerprints; do
  keys=""; for k in ${keyrings//,/ }; do keys="$keys --keyring=/usr/share/keyrings/$k"; done
  sqv $keys --cleartext --output "/out/$suite.Release" "/src/index/$suite/InRelease" > "/out/$suite.signers"
  echo "$suite: InRelease signed by $(tr '\n' ' ' < "/out/$suite.signers")"
done < /out/suites.txt
python3 -I - <<'PY'
import hashlib, json, lzma
def sha(b): return hashlib.sha256(b).hexdigest()
def fields(block):
    out, key = {}, None
    for line in block.split("\n"):
        if line and line[0] not in " \t" and ":" in line:
            key, v = line.split(":", 1); out[key] = v.strip()
        elif key and line.startswith(" "):
            out[key] += "\n" + line.strip()
    return out
suites, record = {}, {"suites": {}, "sources": []}
for line in open("/out/suites.txt").read().split("\n"):
    if not line: continue
    archive, suite, keyrings, fps = line.split()
    signers = open(f"/out/{suite}.signers").read().split()
    if not set(signers) & set(fps.split(",")):
        raise SystemExit(f"{suite}: InRelease not signed by a pinned key (signers {signers})")
    release = open(f"/out/{suite}.Release").read()
    head = fields(release.split("\n\n")[0])
    if head.get("Codename") != suite:
        raise SystemExit(f"{suite}: the signed Release names {head.get('Codename')}")
    sums = {}
    for l in release.split("\n"):
        p = l.split()
        if l.startswith(" ") and len(p) == 3 and len(p[0]) == 64:
            sums[p[2]] = (p[0], int(p[1]))
    raw = open(f"/src/index/{suite}/main-source-Sources.xz", "rb").read()
    if sums.get("main/source/Sources.xz") != (sha(raw), len(raw)):
        raise SystemExit(f"{suite}: Sources.xz does not match the signed Release")
    suites[suite] = [fields(b) for b in lzma.decompress(raw).decode("utf-8", "replace").split("\n\n")]
    record["suites"][suite] = {"archive": archive, "signers": signers, "release_date": head.get("Date"),
                               "inrelease_sha256": sha(open(f"/src/index/{suite}/InRelease", "rb").read()),
                               "sources_xz_sha256": sha(raw)}
for line in open("/out/sources.txt").read().split("\n"):
    if not line: continue
    name, suite, version, directory, orig, orig_sha, deb, deb_sha = line.split()
    st = [f for f in suites[suite] if f.get("Package") == name and f.get("Version") == version]
    if len(st) != 1:
        raise SystemExit(f"{name} {version}: {len(st)} entries in {suite}'s signed Sources")
    listed = {p[2]: (p[0], int(p[1])) for p in (l.split() for l in st[0]["Checksums-Sha256"].split("\n")) if len(p) == 3}
    files = []
    for f, want in ((orig, orig_sha), (deb, deb_sha)):
        data = open(f"/src/files/{f}", "rb").read()
        if listed.get(f) != (sha(data), len(data)) or sha(data) != want:
            raise SystemExit(f"{f}: not the file {suite}'s signed Sources names for {name} {version}")
        files.append({"file": f, "sha256": sha(data), "size": len(data)})
    if st[0].get("Directory") != directory:
        raise SystemExit(f"{name}: Directory {st[0].get('Directory')}")
    record["sources"].append({"name": name, "version": version, "suite": suite, "directory": directory,
                              "files": files, "signed_index": "SHA256 and size equal the signed Sources entry"})
    print(f"source ok {name} {version} ({suite})")
json.dump(record, open("/out/verify.json", "w"), indent=2)
PY
INNER
CURRENT=()

# 2. The builds.
build_one() {
  local out="$1" run="$2"
  rm -rf "$out"
  mkdir -p "$out"
  printf '%s\n' "${SOURCES[@]}" > "$out/sources.txt"
  local c="pp-h700-portlibs-$run-$$"
  docker run --rm -i --name "$c" --pull=never --platform linux/arm64 --network none \
    -v "$SRC_DIR/files:/src:ro" -v "$out:/out" -e JOBS="$JOBS" -e CPU_FLAGS="$CPU_FLAGS" \
    -e SOURCE_DATE_EPOCH="$SOURCE_DATE_EPOCH" -e LC_ALL=C.UTF-8 -e TZ=UTC -e USER=paperplane -e HOSTNAME=docker \
    "$IMAGE" bash -s > "$out/build.log" 2>&1 <<'INNER'
set -euo pipefail
mkdir -p /build /out/logs
LIB=/usr/lib/aarch64-linux-gnu
unpack() {  # name orig debian
  mkdir -p "/build/$1"
  tar -xf "/src/$2" -C "/build/$1" --strip-components=1
  tar -xf "/src/$3" -C "/build/$1"
  cd "/build/$1"
  : > "/out/logs/$1-patches.txt"
  if [ -f debian/patches/series ]; then
    while read -r p opt; do
      case "$p" in ''|'#'*) continue ;; esac
      level=1; case "${opt:-}" in -p*) level="${opt#-p}" ;; esac
      patch "-p$level" -F0 --no-backup-if-mismatch -s < "debian/patches/$p"
      echo "$p $(sha256sum "debian/patches/$p" | cut -d' ' -f1)" >> "/out/logs/$1-patches.txt"
    done < debian/patches/series
  fi
}
src() { sed -n "s/^$1 //p" /out/sources.txt; }

read -r _s _v _d orig _o deb _h <<< "$(src libjpeg-turbo)"
unpack libjpeg-turbo "$orig" "$deb"
cmake -S . -B b -G "Unix Makefiles" -DCMAKE_BUILD_TYPE=Release "-DCMAKE_C_FLAGS=$CPU_FLAGS" \
  -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_INSTALL_LIBDIR=$LIB -DWITH_JPEG8=1 -DENABLE_STATIC=0 -DWITH_TURBOJPEG=0 \
  -DBUILD=20261101 -DCMAKE_SKIP_RPATH=ON > /out/logs/libjpeg-turbo-configure.txt 2>&1
make -C b -j"$JOBS" > /out/logs/libjpeg-turbo-make.txt 2>&1
make -C b install DESTDIR=/stage > /out/logs/libjpeg-turbo-install.txt 2>&1

read -r _s _v _d orig _o deb _h <<< "$(src fluidsynth)"
unpack fluidsynth "$orig" "$deb"
cmake -S . -B b -G "Unix Makefiles" -DCMAKE_BUILD_TYPE=Release "-DCMAKE_C_FLAGS=$CPU_FLAGS" "-DCMAKE_CXX_FLAGS=$CPU_FLAGS" \
  -DCMAKE_INSTALL_PREFIX=/usr -DLIB_SUFFIX=/aarch64-linux-gnu -DCMAKE_SKIP_RPATH=ON \
  -DBUILD_SHARED_LIBS=ON -Denable-alsa=ON -Denable-libsndfile=ON -Denable-threads=ON \
  -Denable-pulseaudio=OFF -Denable-jack=OFF -Denable-pipewire=OFF -Denable-libinstpatch=OFF -Denable-readline=OFF \
  -Denable-sdl2=OFF -Denable-sdl3=OFF -Denable-dbus=OFF -Denable-systemd=OFF -Denable-ladspa=OFF -Denable-lash=OFF \
  -Denable-openmp=OFF -Denable-network=OFF -Denable-ipv6=OFF -Denable-portaudio=OFF -Denable-oss=OFF \
  -Denable-midishare=OFF -Denable-opensles=OFF -Denable-oboe=OFF -Denable-aufile=ON \
  -Denable-profiling=OFF -Denable-trap-on-fpe=OFF -Denable-fpe-check=OFF -Denable-coverage=OFF -Denable-ubsan=OFF \
  > /out/logs/fluidsynth-configure.txt 2>&1
make -C b -j"$JOBS" > /out/logs/fluidsynth-make.txt 2>&1
make -C b install DESTDIR=/stage > /out/logs/fluidsynth-install.txt 2>&1

read -r _s _v _d orig _o deb _h <<< "$(src ffmpeg)"
unpack ffmpeg "$orig" "$deb"
./configure --prefix=/usr --libdir=$LIB --shlibdir=$LIB --incdir=/usr/include \
  --enable-shared --disable-static --disable-programs --disable-doc --disable-autodetect \
  --enable-zlib --enable-bzlib --enable-iconv --disable-avdevice --disable-avfilter --disable-postproc \
  --disable-swresample --disable-debug --disable-stripping --enable-pic \
  "--extra-cflags=$CPU_FLAGS -Wno-error=incompatible-pointer-types -Wno-error=int-conversion -Wno-error=implicit-function-declaration" \
  > /out/logs/ffmpeg-configure.txt 2>&1
make -j"$JOBS" > /out/logs/ffmpeg-make.txt 2>&1
make install DESTDIR=/stage > /out/logs/ffmpeg-install.txt 2>&1

# The run-time libraries: each named file, stripped, 0644, with its soname link.
mkdir -p "/out/install$LIB"
for so in libjpeg.so.8 libfluidsynth.so.3 libavcodec.so.58 libavformat.so.58 libavutil.so.56 libswscale.so.5; do
  found="$(find /stage -name "$so" | LC_ALL=C sort | head -1)"
  real="$(readlink -f "${found:-/nonexistent}")"
  [ -f "$real" ] || { echo "$so was not built" >&2; exit 1; }
  name="$(basename "$real")"
  cp "$real" "/out/install$LIB/$name"
  strip --strip-unneeded "/out/install$LIB/$name"
  chmod 0644 "/out/install$LIB/$name"
  soname="$(readelf -d "/out/install$LIB/$name" | sed -n 's/.*(SONAME).*\[\(.*\)\]/\1/p')"
  [ "$soname" = "$so" ] || { echo "$name: soname $soname, not $so" >&2; exit 1; }
  ln -s "$name" "/out/install$LIB/$so"
done
find /out/install -exec touch -h -d "@$SOURCE_DATE_EPOCH" {} +
cd /out/install
find . -mindepth 1 | LC_ALL=C sort | while read -r f; do
  if [ -L "$f" ]; then echo "link ${f#./} $(readlink "$f")"; elif [ -f "$f" ]; then
    echo "file ${f#./} $(stat -c %a "$f") $(stat -c %s "$f") $(sha256sum "$f" | cut -d' ' -f1)"; fi
done > /out/files.txt
for f in $(find . -type f | LC_ALL=C sort); do
  echo "== ${f#./}"
  readelf -d "$f" | sed -n 's/.*(\(NEEDED\|SONAME\|RUNPATH\|RPATH\)).*\[\(.*\)\]/  \1 \2/p'
done > /out/elf.txt
dpkg-query -W -f '${Package} ${Version} ${Architecture}\n' | sort > /out/packages.txt
{ echo "gcc $(gcc --version | head -1)"; echo "cmake $(cmake --version | head -1)"; } > /out/info.txt
echo "install: $(grep -c '^file' /out/files.txt) files, $(grep -c '^link' /out/files.txt) links"
INNER
}

mkdir -p "$OUT_ROOT"
if [ "$WHAT" = once ]; then
  CURRENT=("pp-h700-portlibs-a-$$")
  build_one "$OUT_ROOT/a" a
  tail -1 "$OUT_ROOT/a/build.log"
  exit 0
fi
CURRENT=("pp-h700-portlibs-a-$$" "pp-h700-portlibs-b-$$")
build_one "$OUT_ROOT/a" a & PA=$!
build_one "$OUT_ROOT/b" b & PB=$!
RA=0; RB=0; wait "$PA" || RA=$?; wait "$PB" || RB=$?
CURRENT=()
[ "$RA" = 0 ] && [ "$RB" = 0 ] || { echo "build failed (a rc=$RA, b rc=$RB): $OUT_ROOT/[ab]/build.log, logs/" >&2; exit 1; }
if cmp -s "$OUT_ROOT/a/files.txt" "$OUT_ROOT/b/files.txt"; then IDENTICAL=true; else IDENTICAL=false; fi
rm -rf "$OUT_ROOT/install"
cp -a "$OUT_ROOT/a/install" "$OUT_ROOT/install"

python3 -I - "$MANIFEST" "$OUT_ROOT" "$IDENTICAL" "$IMAGE" "$(docker image inspect --format '{{.Id}}' "$IMAGE")" \
  "$(sha256 "$ROOT/sdk/glibc/Dockerfile")" "$CPU_FLAGS" "$SNAPSHOT" <<'PY'
import json, os, sys
manifest, out, identical, image, image_id, docker_sha, cpu, snapshot = sys.argv[1:9]
verify = json.load(open(os.path.join(out, "verify", "verify.json")))
files, links = [], []
for line in open(os.path.join(out, "a", "files.txt")).read().splitlines():
    p = line.split()
    if p[0] == "file":
        files.append({"path": p[1], "size": int(p[3]), "sha256": p[4], "mode": "0o" + p[2]})
    else:
        links.append({"path": p[1], "target": p[2]})
patches = {}
for name in ("libjpeg-turbo", "fluidsynth", "ffmpeg"):
    patches[name] = open(os.path.join(out, "a", "logs", f"{name}-patches.txt")).read().split("\n")[:-1]
a = set(open(os.path.join(out, "a", "files.txt")).read().splitlines())
b = set(open(os.path.join(out, "b", "files.txt")).read().splitlines())
record = {
    "note": "The RG SP's Ports libraries built here (tools/build_portlibs.sh): libjpeg.so.8 "
            "(libjpeg-turbo, libjpeg 8 interface), libfluidsynth.so.3 (FluidSynth without its optional sound "
            "servers and front ends) and FFmpeg 4.3's libavcodec.so.58, libavformat.so.58, libavutil.so.56 and "
            "libswscale.so.5 (built-in codecs only), from Debian source packages checked against Debian's signed "
            "Sources indexes, with Debian's patches. Staged by image/ports.py when "
            "the frontend asks for Ports. Written by the script.",
    "sources": verify["sources"], "indexes": verify["suites"],
    "debian_patches": patches,
    "licences": {"libjpeg-turbo": "IJG and BSD-3-Clause (libjpeg-turbo's LICENSE.md), zlib for the SIMD parts",
                 "fluidsynth": "LGPL-2.1-or-later", "ffmpeg": "LGPL-2.1-or-later (built without --enable-gpl or "
                 "--enable-nonfree; FFmpeg's LICENSE.md)"},
    "container": {"sdk": "glibc", "set": "sdk/glibc/sets/portlibs.json", "dockerfile": "sdk/glibc/Dockerfile",
                  "dockerfile_sha256": docker_sha, "debian_snapshot": snapshot, "image_tag": image,
                  "network": "none", "cpu_flags": cpu},
    "install": {"files": files, "links": links, "bytes": sum(f["size"] for f in files)},
    "second_build": {"identical": identical == "true", "differences": sorted(a ^ b)[:20],
                     "how": "two containers at the same time, same inputs; files.txt compared"},
}
with open(manifest, "w") as fh:
    json.dump(record, fh, indent=2)
    fh.write("\n")
print(f"SDK image {image} ({image_id})")
print(f"manifest: {len(files)} files, {len(links)} links, {record['install']['bytes']} bytes, identical {identical}")
if identical != "true":
    sys.exit("the two builds differ")
PY
# The install tree's hashes go to its lock (locks/manifest/portlibs-build.json), when MANIFEST is the repository's.
python3 -I "$ROOT/tools/locks.py" split "$MANIFEST"
