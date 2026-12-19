#!/bin/sh
# Every default image from a fresh clone: clones PaperPlane and the custom menu into an empty folder, fills a download
# cache of its own, builds every input that is not in git and every package with the repositories' own tools, then
# the default images (tools/make_image.sh --device D paperplane). With --ref it compares each image with a normal
# build's (tools/compare_images.py and cmp).
#
#   tools/clean_build.sh [--online | --network] [--no-images] [--ref DIR] DIR
#
# DIR: an empty or missing folder, or one this script used before (done steps are skipped; remove
# DIR/steps/<step>.done to run one again). It ends up holding the clones, cache/ (the download and build caches),
# images/<device>/, logs/<step>.log, times.tsv and summary.txt.
#
# The build never downloads (PP_OFFLINE=1, every proxy variable at a closed port). The download cache is seeded from
# SEED by cloning each pinned file, so it costs no space. The build SDKs are made offline when missing.
#
# --online: no seeding. Each step runs until it needs a download; summary.txt lists what is missing.
# --network: CI's: seeded as usual, but the builders may download what the cache lacks.
# --no-images: every input, but no image.
# --ref DIR: a normal build's images, DIR/<device>/*.img, compared byte for byte.
#
# Environment:
#   PP_REPO, MENU_REPO      what to clone: a path or URL (default this checkout and ../paperplane-menu beside it)
#   PP_REV, MENU_REV        the commit to check out (default the source's HEAD)
#   SEED                    the files to seed from (default ~/.cache/paperplane/sha256)
#   MENU_VERSION            the version pp-menu reports (default the menu clone's commit as the menu's own build
#                           takes it: git describe --always --dirty --exclude='*' --abbrev=12, never a tag)
#   MEDIA_VERSION           the version pp-media reports (default the same)
#   DEVICES                 the images to build (default a10mini-v4 r36s rg-sp rg34xx rg40xxh)
# Needs what README.md "Build" lists and, for the menu's theme, its build_theme.py's libraries. Writes only under DIR
# (and Docker's containers, all --rm), never to a card or a device.
set -eu

HERE=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)

usage() {
	sed -n '2,/^set -eu$/p' "$0" | sed -e '$d' -e 's/^# \{0,1\}//'
	exit 2
}

ONLINE=0
NETWORK=0
IMAGES=1
REF=
while [ $# -gt 1 ]; do
	case $1 in
	--online) ONLINE=1; shift ;;
	--network) NETWORK=1; shift ;;
	--no-images) IMAGES=0; shift ;;
	--ref) [ $# -ge 3 ] || usage; REF=$2; shift 2 ;;
	*) usage ;;
	esac
done
[ $# -eq 1 ] || usage
[ "$ONLINE$NETWORK" != 11 ] || usage
case $1 in -*) usage ;; esac
D=$1
if [ -n "$REF" ]; then
	REF=$(CDPATH='' cd -- "$REF" && pwd)
fi

PP_REPO=${PP_REPO:-$HERE}
MENU_REPO=${MENU_REPO:-$HERE/../paperplane-menu}
SEED=${SEED:-$HOME/.cache/paperplane/sha256}
DEVICES=${DEVICES:-a10mini-v4 r36s rg-sp rg34xx rg40xxh}

mkdir -p "$D"
D=$(CDPATH='' cd -- "$D" && pwd)
if [ ! -d "$D/steps" ] && [ -n "$(ls -A "$D")" ]; then
	echo "clean_build.sh: $D is not empty (and not a folder of an earlier run)" >&2
	exit 2
fi
mkdir -p "$D/steps" "$D/logs" "$D/cache/sha256" "$D/images"
mode=offline
[ "$ONLINE" = 0 ] || mode=online
[ "$NETWORK" = 0 ] || mode=network
if [ -f "$D/steps/mode" ] && [ "$(cat "$D/steps/mode")" != "$mode" ]; then
	echo "clean_build.sh: $D was an $(cat "$D/steps/mode") run" >&2
	exit 2
fi
echo "$mode" >"$D/steps/mode"

PP=$D/paperplane
MENU=$D/paperplane-menu
export PP_DL="$D/cache" PP_CACHE="$D/cache" PAPERPLANE_MENU="$MENU" PAPERPLANE_BASE="$PP"
if [ "$NETWORK" = 0 ]; then
	export PP_OFFLINE=1 http_proxy=http://127.0.0.1:9 https_proxy=http://127.0.0.1:9 HTTP_PROXY=http://127.0.0.1:9 \
		HTTPS_PROXY=http://127.0.0.1:9 ALL_PROXY=http://127.0.0.1:9 all_proxy=http://127.0.0.1:9 no_proxy='' NO_PROXY=''
else
	unset PP_OFFLINE
fi
export PYTHONDONTWRITEBYTECODE=1

case $(uname -s) in Darwin) CLONE="cp -c" ;; *) CLONE="cp --reflink=auto" ;; esac

FAILED=

# step NAME COMMAND...: runs COMMAND (in a subshell, from the PaperPlane clone) once, logged and timed; a step that
# is done is skipped. A failure stops the build, but with --online it is recorded and the next step is tried.
step() {
	name=$1
	shift
	if [ -f "$D/steps/$name.done" ]; then
		printf '%-22s done before, skipped\n' "$name"
		return 0
	fi
	printf '%-22s ' "$name"
	t0=$(date +%s)
	# Not in an if or && list, so the subshell's set -e stops a step at its first failing command.
	set +e
	(
		set -e
		cd "$PP" 2>/dev/null || cd "$D"
		"$@"
	) >"$D/logs/$name.log" 2>&1 </dev/null
	rc=$?
	set -e
	t=$(($(date +%s) - t0))
	printf '%s\t%s\t%s\n' "$name" "$t" "$rc" >>"$D/times.tsv"
	if [ "$rc" = 0 ]; then
		touch "$D/steps/$name.done"
		printf '%ss\n' "$t"
		return 0
	fi
	printf 'FAILED (%ss, exit %s): %s\n' "$t" "$rc" "$D/logs/$name.log"
	if [ "$ONLINE" = 1 ]; then
		FAILED="$FAILED $name"
		return 0
	fi
	tail -n 20 "$D/logs/$name.log" >&2
	exit 1
}

clone() {
	git clone -q "$PP_REPO" "$PP"
	git clone -q "$MENU_REPO" "$MENU"
	[ -z "${PP_REV:-}" ] || git -C "$PP" checkout -q --detach "$PP_REV"
	[ -z "${MENU_REV:-}" ] || git -C "$MENU" checkout -q --detach "$MENU_REV"
	git -C "$PP" log -1 --format='PaperPlane %H %s'
	git -C "$MENU" log -1 --format='menu %H %s'
}

# seed: a clone of each pinned file of SEED into the download cache, checked by its hash.
seed() {
	python3 -I tools/fetch.py list --json >"$D/logs/pins.json"
	python3 -I - "$D/logs/pins.json" "$SEED" "$D/cache/sha256" "$CLONE" <<'PY'
import hashlib, json, os, subprocess, sys
pins, seed, cache, clone = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4].split()
want = sorted({e["sha256"] for e in json.load(open(pins)) if e.get("sha256")})
missing = []
for h in want:
    src, dst = os.path.join(seed, h), os.path.join(cache, h)
    if os.path.exists(dst):
        continue
    if not os.path.isfile(src):
        missing.append(h)
        continue
    subprocess.run(clone + [src, dst + ".part"], check=True)
    d = hashlib.sha256()
    with open(dst + ".part", "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            d.update(block)
    if d.hexdigest() != h:
        raise SystemExit(f"{src}: not the file of its name")
    os.chmod(dst + ".part", 0o444)
    os.replace(dst + ".part", dst)
print(f"seeded {len(want) - len(missing)} of {len(want)} pinned files; not in {seed}: {len(missing)}")
for h in missing:
    print("missing", h)
PY
	[ "$NETWORK" = 1 ] || python3 -I tools/fetch.py check
}

# debs MANIFEST OUT_ROOT: a Debian set (tools/fetch_debian_set.sh's default mode: verify, unpack twice, compare).
# Both as absolute paths: OUT_ROOT's folders are Docker bind mounts.
debs() {
	LIBS_MANIFEST=$PP/$1 OUT_ROOT=$PP/$2 tools/fetch_debian_set.sh
}

packages() {
	python3 -I tools/pkg.py list >"$D/logs/packages.txt"
	# shellcheck disable=SC2046
	python3 -I tools/pkg.py build $(cut -d' ' -f1 "$D/logs/packages.txt")
	python3 -I tools/pkg.py check
}

menu_parts() {
	cd "$MENU"
	sh scripts/fetch_sources.sh
	python3 -I scripts/stage_assets.py
	python3 -I scripts/build_theme.py
}

media() {
	cd "$MENU"
	PP_VERSION=${MEDIA_VERSION:-$(git describe --always --dirty --exclude='*' --abbrev=12)} PLATFORM=$1 sh scripts/build_media.sh
}

image() {
	PP_VERSION=${MENU_VERSION:-$(git -C "$MENU" describe --always --dirty --exclude='*' --abbrev=12)} \
		tools/make_image.sh --device "$1" paperplane --rebuild quick --out "$D/images/$1"
}

compare() {
	rc=0
	for dev in $DEVICES; do
		old=$(ls "$REF/$dev"/*.img) new=$(ls "$D/images/$dev"/*.img)
		python3 -I tools/compare_images.py "$old" "$new" >"$D/images/$dev/compare.txt" 2>&1 || rc=1
		if cmp -s "$old" "$new"; then same=byte-identical; else same=bytes-differ; rc=1; fi
		echo "$dev $(basename "$new") $same: $(tail -n 1 "$D/images/$dev/compare.txt")"
	done
	return $rc
}

echo "clean_build.sh: $mode build in $D"
step clone clone
if [ "$ONLINE" = 0 ]; then step seed seed; fi
step debs-games debs packages/debian-sets/games-libs.json work/h700-libs
step debs-glvnd debs packages/debian-sets/games-glvnd.json work/h700-glvnd
step debs-ports debs packages/debian-sets/ports-libs.json work/h700-ports-libs
step debs-mesa-build debs packages/mesa/build-debs.json work/mesa-build-debs
step debs-gl-build debs packages/debian-sets/gl-build-debs.json work/gl-build-debs
step debs-bt debs packages/debian-sets/bt-libs.json work/h700-bt-libs
step debs-btaudio debs packages/debian-sets/btaudio-libs.json work/h700-btaudio-libs
step debs-ppbt-build debs packages/ppbt-agent/build-debs.json work/ppbt-agent/sysroot
step kernel-rk3326 tools/build_kernel.sh rk3326 g7
step kernel-h700 tools/build_kernel.sh h700 h1
step loader-h700 tools/build_loader_h700.sh
step loader-rk3326 tools/build_loader_rk3326.sh
step mesa tools/build_mesa.sh
step portlibs tools/build_portlibs.sh
step ports tools/build_ports.sh
step ppbt-agent tools/build_ppbt_agent.sh
step packages packages
step menu-parts menu_parts
step media-rk3326 media rk3326
step media-h700 media h700
if [ "$IMAGES" = 1 ]; then
	for dev in $DEVICES; do
		step "image-$dev" image "$dev"
	done
fi
step git-status git -C "$PP" status --short
step git-status-menu git -C "$MENU" status --short

{
	echo "clean_build.sh $mode build, $(date '+%Y-%m-%d %H:%M')"
	git -C "$PP" log -1 --format='PaperPlane %h' 2>/dev/null || true
	git -C "$MENU" log -1 --format='menu %h' 2>/dev/null || true
	awk -F'\t' '{ s += $2; printf "%-22s %6ds  exit %s\n", $1, $2, $3 } END { printf "%-22s %6ds\n", "total", s }' \
		"$D/times.tsv"
	for f in git-status git-status-menu; do
		[ ! -s "$D/logs/$f.log" ] || { echo "$f: the build changed tracked files:"; cat "$D/logs/$f.log"; }
	done
	if [ "$ONLINE" = 1 ]; then
		for name in $FAILED; do
			echo "$name stopped: $(grep -m1 -i 'download cache\|PP_OFFLINE\|not found\|no such\|missing' \
				"$D/logs/$name.log" || tail -n 1 "$D/logs/$name.log")"
		done
		(cd "$PP" && python3 -I tools/fetch.py check) || true
	fi
	for dev in $DEVICES; do
		ls "$D/images/$dev"/*.img 2>/dev/null || true
	done
} >"$D/summary.txt" 2>&1
if [ -n "$REF" ] && [ "$ONLINE" = 0 ] && [ "$IMAGES" = 1 ]; then
	echo "Compared with $REF:" >>"$D/summary.txt"
	if compare >>"$D/summary.txt" 2>&1; then same=0; else same=1; fi
fi
cat "$D/summary.txt"
[ -z "$FAILED" ] || exit 1
[ "${same:-0}" = 0 ]
