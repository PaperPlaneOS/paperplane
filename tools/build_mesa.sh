#!/bin/bash
# Build Mesa (Panfrost) inside throwaway arm64 Docker containers (the glibc SDK, set games). The output is an install
# tree for the image builder and for RetroArch's build.
#
#   tools/build_mesa.sh                  # build twice, compare, write the manifest
#   tools/build_mesa.sh once             # build once (no comparison, no manifest)
#   tools/build_mesa.sh compare-sources  # signature, and the GitLab archive's tree
#
# Source: Mesa's release tarball, pinned in packages/mesa/package.json; compare-sources also checks its OpenPGP
# signature against a pinned key and compares its tree with GitLab's archive of the tag (ROCKNIX's pin).
# Two stages, as ROCKNIX builds Panfrost: the host tools that compile Panfrost's internal shaders (never shipped), then
# Panfrost only, with EGL, GLES, desktop GL and GBM through glvnd (Debian's glvnd libraries); no X11, Wayland, Vulkan
# or LLVM. packages/mesa/patches/*.patch are applied exactly (no offset, no fuzz) by a short Python step, since the
# SDK image has no patch(1). glvnd's build headers come from packages/mesa/build-debs.json (GLVND_DEV).
#
# The containers run with --rm, --network none and a name starting pp-h700-mesa-; nothing else is touched. Build
# path, time, TZ and locale are fixed. Output: work/mesa-build/h700/ (OUT_ROOT): a/ and b/ (the two builds), then
# install/, mesa-install.tar.gz and packages/mesa/pins.json.
#
# Environment: JOBS (default 12), OUT_ROOT, GLVND_DEV (default work/mesa-build-debs/root); for a check run, MANIFEST
# (default packages/mesa/pins.json).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WHAT="${1:-all}"
case "$WHAT" in
  all | once | compare-sources) ;;
  *) echo "usage: $0 [all|once|compare-sources]" >&2; exit 2 ;;
esac
JOBS="${JOBS:-12}"
OUT_ROOT="${OUT_ROOT:-$ROOT/work/mesa-build/h700}"
MANIFEST="${MANIFEST:-$ROOT/packages/mesa/pins.json}"
GLVND_DEV="${GLVND_DEV:-$ROOT/work/mesa-build-debs/root}"

# Pins: the recipe, packages/mesa/package.json "source" (the release tarball, where its SHA-256 is published; the
# signature and its key; GitLab's archive of the tag, ROCKNIX's pin, for compare-sources).
RECIPE="$ROOT/packages/mesa/package.json"
recipe() { python3 -I -c 'import json,sys
d=json.load(open(sys.argv[1]))
for k in sys.argv[2].split("."): d=d[k]
print(d)' "$RECIPE" "$1"; }
MESA_VERSION="$(recipe source.version)"
MESA_URL="$(recipe source.url)"
MESA_SHA256="$(recipe source.sha256)"
GITLAB_URL="$(recipe source.cross_check.url)"
GITLAB_SHA256="$(recipe source.cross_check.sha256)"
SIG_URL="$(recipe source.signature.url)"
SIG_SHA256="$(recipe source.signature.sha256)"
SIG_KEY="$(recipe source.signature.key_fingerprint)"
# The build environment: the glibc SDK with Mesa's build packages (sdk/glibc, set games), made offline from the
# download cache by tools/sdk.py when missing; its base image and snapshot go into the record.
BASE_IMAGE="$(python3 -I "$ROOT/tools/sdk.py" get glibc base_image)"
SNAPSHOT="$(python3 -I "$ROOT/tools/sdk.py" get glibc snapshot)"
SOURCE_DATE_EPOCH=1794441600
CPU_FLAGS="-O2 -mcpu=cortex-a53"

SRC_DIR="$ROOT/work/src/mesa-$MESA_VERSION"
TARBALL="$SRC_DIR/mesa-$MESA_VERSION.tar.xz"
GITLAB_TARBALL="$SRC_DIR/gitlab-mesa-mesa-$MESA_VERSION.tar.gz"
PATCH_DIR="$ROOT/packages/mesa/patches"

sha256() { shasum -a 256 "$1" | cut -d' ' -f1; }

# fetch <url> <file> <sha256>: <file> holds the pinned bytes, from the download cache (tools/fetch.py: PP_DL,
# the network only for a file the cache lacks, never with PP_OFFLINE=1).
fetch() { python3 -I "$ROOT/tools/fetch.py" get --url "$1" --out "$2" --sha256 "$3"; }

IMAGE="$(python3 -I "$ROOT/tools/sdk.py" tag glibc games)"

ensure_image() { python3 -I "$ROOT/tools/sdk.py" image glibc games >/dev/null; }

CURRENT=""
cleanup() { [ -z "$CURRENT" ] || docker stop -t 0 "$CURRENT" >/dev/null 2>&1 || true; }
trap cleanup EXIT

if [ "$WHAT" = compare-sources ]; then
  fetch "$MESA_URL" "$TARBALL" "$MESA_SHA256"
  fetch "$GITLAB_URL" "$GITLAB_TARBALL" "$GITLAB_SHA256"
  fetch "$SIG_URL" "$TARBALL.sig" "$SIG_SHA256"
  ensure_image
  mkdir -p "$OUT_ROOT"
  CURRENT="pp-h700-mesa-compare-$$"
  docker run --rm -i --name "$CURRENT" --pull=never --platform linux/arm64 --network none \
    -v "$SRC_DIR:/src:ro" -e V="$MESA_VERSION" -e KEY="$SIG_KEY" -e LC_ALL=C.UTF-8 \
    "$IMAGE" bash -s <<'INNER' > "$OUT_ROOT/source-compare.txt"
set -euo pipefail
mkdir -p /c/rel /c/git
tar -C /c/rel -xJf "/src/mesa-$V.tar.xz"
tar -C /c/git -xzf "/src/gitlab-mesa-mesa-$V.tar.gz"
cd /c
signer="$(sqv --keyring "rel/mesa-$V/docs/release-maintainers-keys.asc" "/src/mesa-$V.tar.xz.sig" "/src/mesa-$V.tar.xz")"
echo "signature: good, key $signer ($(sqv --version | head -1))"
[ "$signer" = "$KEY" ] || { echo "signature: key is not the pinned $KEY" >&2; exit 1; }
echo "release tarball: $(find rel/mesa-$V -type f | wc -l) files; GitLab archive: $(find git/mesa-mesa-$V -type f | wc -l) files"
echo "== diff -rq (release against GitLab archive)"
diff -rq "rel/mesa-$V" "git/mesa-mesa-$V" || true
INNER
  CURRENT=""
  cat "$OUT_ROOT/source-compare.txt"
  exit 0
fi

fetch "$MESA_URL" "$TARBALL" "$MESA_SHA256"
ensure_image

# Stage 1: only what Panfrost's build runs (mesa_clc, vtn_bindgen2, panfrost_compile); -Dtools=
# panfrost is what pulls src/panfrost/clc in without a gallium driver (src/panfrost/meson.build).
HOST_OPTS=(
  --prefix=/opt/mesa-host --buildtype=release --wrap-mode=nodownload
  -Dgallium-drivers= -Dvulkan-drivers= -Dplatforms= -Dglx=disabled -Degl=disabled
  -Dgbm=disabled -Dopengl=false -Dgles1=disabled -Dgles2=disabled
  -Dtools=panfrost -Dmesa-clc=enabled -Dprecomp-compiler=enabled
  -Dinstall-mesa-clc=true -Dinstall-precomp-compiler=true
  -Dllvm=enabled -Dshared-llvm=enabled -Dspirv-tools=enabled
  -Dxmlconfig=disabled -Dexpat=disabled -Dzstd=disabled -Dvalgrind=disabled
  -Dlibunwind=disabled -Dlmsensors=disabled -Ddisplay-info=disabled -Dglvnd=disabled
  -Dallow-fallback-for=
)
# Stage 2: the device's libraries.
TARGET_OPTS=(
  --prefix=/usr --libdir=lib/aarch64-linux-gnu --buildtype=plain -Db_ndebug=true
  --wrap-mode=nodownload
  "-Dc_args=$CPU_FLAGS" "-Dcpp_args=$CPU_FLAGS"
  -Dgallium-drivers=panfrost -Dvulkan-drivers= -Dplatforms=
  -Degl=enabled -Dgbm=enabled -Dgles2=enabled -Dgles1=enabled -Dopengl=true
  -Dglx=disabled -Dglvnd=enabled
  -Dllvm=disabled -Dmesa-clc=system -Dprecomp-compiler=system -Dspirv-tools=disabled
  -Dtools= -Dgallium-va=disabled -Dgallium-rusticl=false -Dteflon=false -Dperfetto=false
  -Dpanfrost-rust=false
  -Dxmlconfig=disabled -Dexpat=disabled -Dzstd=disabled -Dzlib=enabled -Dshader-cache=enabled
  -Dvalgrind=disabled -Dlibunwind=disabled -Dlmsensors=disabled -Ddisplay-info=disabled
  -Dbuild-tests=false -Dhtml-docs=disabled -Dallow-fallback-for=
)

# build_one <output dir> <run name>
build_one() {
  local out="$1" run="$2"
  rm -rf "$out"
  mkdir -p "$out"
  CURRENT="pp-h700-mesa-$run-$$"
  echo "== Mesa $MESA_VERSION ($run): container $CURRENT, output $out"
  {
    printf 'host %s\n' "${HOST_OPTS[@]}"
    printf 'target %s\n' "${TARGET_OPTS[@]}"
    for p in "$PATCH_DIR"/*.patch; do
      if [ -f "$p" ]; then printf 'patch %s %s\n' "$(basename "$p")" "$(sha256 "$p")"; fi
    done
    printf 'glvnd-dev %s\n' "$(cd "$GLVND_DEV" && find . -type f | LC_ALL=C sort | xargs shasum -a 256 | shasum -a 256 | cut -d' ' -f1)"
  } > "$out/options.txt"
  docker run --rm -i --name "$CURRENT" --pull=never --platform linux/arm64 --network none \
    -v "$SRC_DIR:/src:ro" -v "$PATCH_DIR:/patches:ro" -v "$GLVND_DEV:/glvnd-dev:ro" -v "$out:/out" \
    -e V="$MESA_VERSION" -e JOBS="$JOBS" -e SOURCE_DATE_EPOCH="$SOURCE_DATE_EPOCH" \
    -e LC_ALL=C.UTF-8 -e TZ=UTC -e USER=paperplane -e HOSTNAME=docker \
    "$IMAGE" bash -s <<'INNER' 2>&1 | tee "$out/build.log"
set -euo pipefail
start=$(date +%s)
mkdir -p /build /out/logs
cd /build
tar -xJf "/src/mesa-$V.tar.xz"
SRC="/build/mesa-$V"
mapfile -t HOST < <(sed -n 's/^host //p' /out/options.txt)
mapfile -t TARGET < <(sed -n 's/^target //p' /out/options.txt)

# PaperPlane's patches (options.txt names them with their hashes), exactly as written.
mapfile -t PATCHES < <(sed -n 's/^patch //p' /out/options.txt)
: > /out/logs/patches.txt
for line in "${PATCHES[@]}"; do
  name="${line%% *}" want="${line#* }"
  [ "$(sha256sum "/patches/$name" | cut -d' ' -f1)" = "$want" ] || { echo "patch $name changed during the build" >&2; exit 1; }
  echo "== patch $name"
  python3 -I - "$SRC" "/patches/$name" >> /out/logs/patches.txt <<'PY'
import os, re, sys
src, patch = sys.argv[1], sys.argv[2]
lines = open(patch, encoding="utf-8").read().split("\n")
if lines and lines[-1] == "":
    lines.pop()
files, i = [], 0
while i < len(lines):
    if lines[i].startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
        old = lines[i][4:].split("\t")[0]
        new = lines[i + 1][4:].split("\t")[0]
        if not (old.startswith("a/") and new.startswith("b/") and old[2:] == new[2:]):
            sys.exit(f"{patch}: unexpected file names {old} {new}")
        files.append((new[2:], []))
        i += 2
        continue
    m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", lines[i])
    if m:
        if not files:
            sys.exit(f"{patch}: hunk before a file header")
        start, n_old = int(m.group(1)), int(m.group(2) or 1)
        new_start, n_new = int(m.group(3)), int(m.group(4) or 1)
        body, i = [], i + 1
        while i < len(lines) and (n_old or n_new):
            l = lines[i]
            tag, text = (l[0], l[1:]) if l else (" ", "")
            if tag not in " +-":
                sys.exit(f"{patch}: bad hunk line {i + 1}")
            if tag != "+": n_old -= 1
            if tag != "-": n_new -= 1
            body.append((tag, text))
            i += 1
        if n_old or n_new or (i < len(lines) and lines[i].startswith("\\")):
            sys.exit(f"{patch}: hunk at line {start} does not match its header")
        files[-1][1].append((start, new_start, body))
        continue
    i += 1  # description and "diff" lines
if not files:
    sys.exit(f"{patch}: no files")
for rel, hunks in files:
    path = os.path.join(src, rel)
    with open(path, encoding="utf-8", newline="") as fh:
        text = fh.read()
    if not text.endswith("\n"):
        sys.exit(f"{rel}: no newline at the end")
    have = text[:-1].split("\n")
    out, pos, shift = [], 0, 0
    for start, new_start, body in hunks:
        old = [t for tag, t in body if tag != "+"]
        at = start - 1 if old else start
        if at < pos or have[at:at + len(old)] != old or new_start - 1 != at + shift:
            sys.exit(f"{rel}: hunk @@ -{start} does not apply exactly")
        out += have[pos:at] + [t for tag, t in body if tag != "-"]
        shift += sum(1 for tag, _ in body if tag == "+") - sum(1 for tag, _ in body if tag == "-")
        pos = at + len(old)
    out += have[pos:]
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write("\n".join(out) + "\n")
    print(f"{os.path.basename(patch)}: {rel}: {len(hunks)} hunks applied exactly")
PY
done
cat /out/logs/patches.txt

echo "== stage 1: host tools"
meson setup /build/host "$SRC" "${HOST[@]}" > /out/logs/host-setup.txt
ninja -C /build/host -j"$JOBS" > /out/logs/host-ninja.txt
meson install -C /build/host --no-rebuild > /out/logs/host-install.txt
cp /build/host/meson-logs/meson-log.txt /out/logs/host-meson-log.txt
for t in mesa_clc vtn_bindgen2 panfrost_compile; do
  [ -x "/opt/mesa-host/bin/$t" ] || { echo "stage 1 did not install $t" >&2; exit 1; }
done
(cd /opt/mesa-host && find . -type f | sort | xargs sha256sum) > /out/host-tools.sha256
t1=$(date +%s)

echo "== stage 2: target"
want="$(sed -n 's/^glvnd-dev //p' /out/options.txt)"
[ "$(cd /glvnd-dev && find . -type f | LC_ALL=C sort | xargs sha256sum | sha256sum | cut -d' ' -f1)" = "$want" ] \
  || { echo "glvnd's build files changed during the build" >&2; exit 1; }
cp -a /glvnd-dev/usr/. /usr/
pkg-config --modversion libglvnd > /out/logs/glvnd-dev.txt
export PATH="/opt/mesa-host/bin:$PATH"
meson setup /build/target "$SRC" "${TARGET[@]}" > /out/logs/target-setup.txt
cp /build/target/meson-logs/meson-log.txt /out/logs/target-meson-log.txt
ninja -C /build/target -j"$JOBS" > /out/logs/target-ninja.txt
DESTDIR=/build/install meson install -C /build/target --no-rebuild --strip > /out/logs/target-install.txt
t2=$(date +%s)

# What meson found (the setup summary) for the record.
sed -n '/^Message: Configuration summary/,$p;/^mesa [0-9]/,$p' /out/logs/target-setup.txt > /out/logs/target-summary.txt || true

find /build/install -exec touch -h -d "@$SOURCE_DATE_EPOCH" {} +
cp -a /build/install /out/install
tar --sort=name --mtime="@$SOURCE_DATE_EPOCH" --owner=0 --group=0 --numeric-owner \
  -C /build/install -cf - . | gzip -9n > /out/mesa-install.tar.gz
(cd /build/install && find . -type f | sort | xargs sha256sum) > /out/files.sha256
(cd /build/install && find . -type l | sort | while read -r l; do echo "$l -> $(readlink "$l")"; done) > /out/links.txt

# ELF facts: size, soname, DT_NEEDED, RUNPATH, the newest version of each versioned dependency.
{
  cd /build/install
  find . -type f | sort | while read -r f; do
    file -b "$f" | grep -q '^ELF' || continue
    echo "file $f"
    echo "  size $(stat -c %s "$f")"
    echo "  type $(file -b "$f" | cut -d, -f1-3)"
    readelf -d "$f" | sed -n 's/.*(SONAME).*\[\(.*\)\]/  soname \1/p'
    readelf -d "$f" | sed -n 's/.*(NEEDED).*\[\(.*\)\]/  needed \1/p'
    readelf -d "$f" | sed -n 's/.*(\(RUNPATH\|RPATH\)).*\[\(.*\)\]/  \1 \2/p'
    readelf -V "$f" | { grep -o 'Name: [A-Z_]*[0-9.]*' || true; } | sed 's/Name: //' \
      | { grep -E '^(GLIBC|GLIBCXX|CXXABI|GCC)_[0-9]' || true; } \
      | sort -u | sort -t_ -k1,1 -k2,2V | awk -F_ '{v[$1]=$0} END {for (k in v) print "  newest " v[k]}' | sort
    readelf -n "$f" | sed -n 's/.*Build ID: /  build_id /p'
  done
} > /out/elf-report.txt
dpkg-query -W -f '${Package} ${Version} ${Architecture}\n' | sort > /out/packages.txt

# Licence survey: every source file meson compiled for the installed targets (headers not
# included), with its SPDX tag, or a note when it has none.
meson introspect /build/target --targets > /build/targets.json
python3 -I - /build/targets.json "$SRC" > /out/licences.txt <<'PY'
import collections, json, os, re, sys
targets, src = json.load(open(sys.argv[1])), sys.argv[2]
files = set()
for t in targets:
    if not t.get("installed"):
        continue
    for s in t.get("target_sources", []):
        for f in s.get("sources", []) + s.get("generated_sources", []):
            files.add(f)
# Installed targets link static helper libraries: take every target's sources too, but only
# libraries (static_library), as those are what gets linked in.
for t in targets:
    if t.get("type") == "static library":
        for s in t.get("target_sources", []):
            for f in s.get("sources", []) + s.get("generated_sources", []):
                files.add(f)
tags = collections.Counter()
untagged = collections.Counter()
examples = collections.defaultdict(list)
for f in sorted(files):
    if not f.startswith(src + "/") or not os.path.isfile(f):
        tags["(generated in the build tree)"] += 1
        continue
    head = open(f, errors="replace").read(4000)
    m = re.search(r"SPDX-License-Identifier:\s*([^\n*]+)", head)
    if m:
        tag = m.group(1).strip().rstrip("*/ ").strip()
    elif "Permission is hereby granted, free of charge" in head:
        tag = "(no SPDX tag; MIT-style permission text)"
    else:
        tag = "(no SPDX tag; other or none)"
    tags[tag] += 1
    if len(examples[tag]) < 5 or tag.startswith("(no SPDX tag; other"):
        examples[tag].append(os.path.relpath(f, src))
print("compiled source files:", len(files))
for tag, n in tags.most_common():
    print(f"{n:6d}  {tag}")
    for e in examples.get(tag, []):
        print(f"          {e}")
PY
{
  echo "mesa $V"
  echo "gcc $(gcc --version | head -1)"
  echo "ld $(ld --version | head -1)"
  echo "meson $(meson --version)"
  echo "ninja $(ninja --version)"
  echo "python $(python3 --version)"
  echo "llvm_config $(llvm-config-19 --version)"
  echo "stage1_seconds $((t1 - start))"
  echo "stage2_seconds $((t2 - t1))"
  echo "elapsed_seconds $(( $(date +%s) - start ))"
} > /out/info.txt
cat /out/info.txt
INNER
  CURRENT=""
}

mkdir -p "$OUT_ROOT"
build_one "$OUT_ROOT/a" a
if [ "$WHAT" = once ]; then
  echo "== done (once): $OUT_ROOT/a"
  exit 0
fi
build_one "$OUT_ROOT/b" b

# The two builds, file by file.
rm -rf "$OUT_ROOT/install" "$OUT_ROOT/mesa-install.tar.gz"
cp -a "$OUT_ROOT/a/install" "$OUT_ROOT/install"
cp "$OUT_ROOT/a/mesa-install.tar.gz" "$OUT_ROOT/mesa-install.tar.gz"

python3 -I - "$ROOT" "$OUT_ROOT" "$MANIFEST" "$RECIPE" "$ROOT/sdk/glibc/Dockerfile" "$BASE_IMAGE" "$SNAPSHOT" "$IMAGE" \
  "$(docker image inspect --format '{{.Id}}' "$IMAGE")" "$SOURCE_DATE_EPOCH" "$CPU_FLAGS" <<'PY'
import hashlib, json, os, sys
(root, out, manifest, recipe, dockerfile, base, snap, image, image_id, epoch, cpu_flags) = sys.argv[1:]
pkg = json.load(open(recipe))
src = pkg["source"]
version, url, tar_sha = src["version"], src["url"], src["sha256"]

def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

def lines(path):
    with open(path) as fh:
        return [l.rstrip("\n") for l in fh]

def tree(d):
    files = {}
    for line in lines(os.path.join(d, "files.sha256")):
        digest, name = line.split(None, 1)
        files[name[2:] if name.startswith("./") else name] = digest
    return files

a, b = os.path.join(out, "a"), os.path.join(out, "b")
fa, fb = tree(a), tree(b)
differ = sorted(n for n in set(fa) | set(fb) if fa.get(n) != fb.get(n))
same = {
    "files": not differ,
    "links": lines(os.path.join(a, "links.txt")) == lines(os.path.join(b, "links.txt")),
    "mesa-install.tar.gz": sha(os.path.join(a, "mesa-install.tar.gz")) == sha(os.path.join(b, "mesa-install.tar.gz")),
    "host_tools": lines(os.path.join(a, "host-tools.sha256")) == lines(os.path.join(b, "host-tools.sha256")),
}

elf, cur = {}, None
for line in lines(os.path.join(a, "elf-report.txt")):
    if line.startswith("file "):
        cur = line[5:].lstrip("./")
        elf[cur] = {"needed": [], "newest": []}
    else:
        key, _, val = line.strip().partition(" ")
        if key in ("needed", "newest"):
            elf[cur][key].append(val)
        elif key == "size":
            elf[cur][key] = int(val)
        else:
            elf[cur][key] = val

installed = []
for name in sorted(fa):
    p = os.path.join(out, "install", name)
    installed.append({"path": name, "size": os.path.getsize(p), "sha256": fa[name]})
links = []
for line in lines(os.path.join(a, "links.txt")):
    name, _, target = line.partition(" -> ")
    links.append({"path": name.lstrip("./"), "target": target})

info = dict(l.split(" ", 1) for l in lines(os.path.join(a, "info.txt")))
cmp_file = os.path.join(out, "source-compare.txt")
compare = lines(cmp_file) if os.path.exists(cmp_file) else "not run: tools/build_mesa.sh compare-sources"

opts = lines(os.path.join(a, "options.txt"))
data = {
    "note": "Written by tools/build_mesa.sh. The install tree is work/mesa-build/h700/install/ (not in git).",
    "source": {
        "name": src["name"], "url": url, "sha256": tar_sha,
        "sha256_published_by": src["sha256_published_by"],
        "file": f"work/src/mesa-{version}/mesa-{version}.tar.xz",
        "licence": pkg["licence"],
        "cross_check": {"url": src["cross_check"]["url"], "sha256": src["cross_check"]["sha256"],
                        "pinned_by": src["cross_check"]["pinned_by"],
                        "file": f"work/src/mesa-{version}/gitlab-mesa-mesa-{version}.tar.gz",
                        "result": compare},
        "signature": {"url": src["signature"]["url"], "sha256": src["signature"]["sha256"],
                      "key_fingerprint": src["signature"]["key_fingerprint"],
                      "result": "tools/build_mesa.sh compare-sources (first line of cross_check.result)"},
    },
    "container": {"sdk": "glibc", "set": "sdk/glibc/sets/games.json", "dockerfile": os.path.relpath(dockerfile, root),
                  "dockerfile_sha256": sha(dockerfile),
                  "base_image": base, "debian_snapshot": snap, "image_tag": image,
                  "image_id": image_id, "platform": "linux/arm64 (native on an arm64 host)"},
    "toolchain": {k: info.get(k) for k in ("gcc", "ld", "meson", "ninja", "python", "llvm_config")},
    "build_env": {"SOURCE_DATE_EPOCH": int(epoch), "build_path": f"/build/mesa-{version}",
                  "cpu_flags": cpu_flags, "network": "none"},
    "options": {"host_tools": [o[5:] for o in opts if o.startswith("host ")],
                "target": [o[7:] for o in opts if o.startswith("target ")]},
    "patches": [dict(file="packages/mesa/patches/" + o.split()[1], sha256=o.split()[2],
                     applied="exactly (no offset, no fuzz), before stage 1; logs/patches.txt")
                for o in opts if o.startswith("patch ")],
    "host_tools_sha256": lines(os.path.join(a, "host-tools.sha256")),
    "install": {"tree": "work/mesa-build/h700/install",
                "tarball": dict(path="work/mesa-build/h700/mesa-install.tar.gz",
                                sha256=sha(os.path.join(out, "mesa-install.tar.gz")),
                                size=os.path.getsize(os.path.join(out, "mesa-install.tar.gz"))),
                "files": installed, "links": links,
                "total_bytes": sum(f["size"] for f in installed),
                "elf": elf},
    "runtime": {
        "label": "From Mesa 26.2.4's source and strings of the built files; nothing run on the device",
        "gbm_backend": "libgbm.so.1 dlopens dri_gbm.so from $GBM_BACKENDS_PATH (colon list), else from the "
                       "compiled-in /usr/lib/aarch64-linux-gnu/gbm (src/gbm/main/backend.c); $GBM_BACKEND "
                       "names another backend; the env vars are ignored for setuid programs",
        "egl_and_gles": "glvnd: libEGL_mesa.so.0 links libgallium-26.2.4.so directly (DT_NEEDED); "
                        "glvnd's libEGL.so.1 (Debian's, the games set) finds it by share/glvnd/egl_vendor.d/50_mesa.json; "
                        "GLES 1/2/3 and desktop GL reach libgallium through glvnd's libGLdispatch.so.0; "
                        "no *_dri.so files are built or looked for",
        "library_lookup": "the dynamic linker finds libgallium, libgbm, libdrm etc. as usual: default "
                          "paths, or LD_LIBRARY_PATH / an rpath if installed elsewhere",
        "display": "EGL platform drm (GBM) and surfaceless; on a display-only platform DRM device "
                   "(sun4i-drm) the gallium loader falls back to kmsro, which renders on the "
                   "panfrost render node (src/gallium/auxiliary/pipe-loader/pipe_loader_drm.c)",
        "driconf": "xmlconfig disabled: no drirc files are read; built-in defaults and environment only",
        "shader_cache": "built in and on by default (zlib); directory $MESA_SHADER_CACHE_DIR, else "
                        "$XDG_CACHE_HOME/mesa_shader_cache, else $HOME/.cache/...; "
                        "MESA_SHADER_CACHE_DISABLE=true turns it off",
    },
    "build_seconds": {"stage1": int(info["stage1_seconds"]), "stage2": int(info["stage2_seconds"]),
                      "total": int(info["elapsed_seconds"])},
    "built_twice_identical": all(same.values()),
    "second_build": dict(same, differing_files=differ),
}
with open(manifest, "w") as fh:
    json.dump(data, fh, indent=2)
    fh.write("\n")
print("identical:", same, "differing:", differ)
if not all(same.values()):
    sys.exit("the two builds differ")
PY
# The install tree's hashes go to its lock (locks/packages/mesa/pins.json), when MANIFEST is the repository's.
python3 -I "$ROOT/tools/locks.py" split "$MANIFEST"
echo "== done: $OUT_ROOT"
