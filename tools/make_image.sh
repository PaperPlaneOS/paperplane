#!/bin/sh
# One image from start to finish: the custom menu's frontend folder if asked, the image, then the frontend's own
# checks of the image. A thin wrapper around tools/build_image.py. Writes only under work/ (or --out) here and in the
# menu's build folders, never to a card or a device.
#
#   tools/make_image.sh                        asks what to build (the A10 Mini V4)
#   tools/make_image.sh [--device NAME] KIND [--rebuild quick|full|none] [--frontend DIR]
#                       [--test KIT [--dev-version N] [--update-url URL]] [--candidate] [--out DIR] [--verify]
#
# --device: a folder of devices/ (a10mini-v4, the default; r36s, r36s-universal, r36h-promax, rg-sp, rg34xx, rg40xxh,
# rg35xx-plus, rg35xx-sp, rg40xxv, rgcubexx, rg35xx-h, rg35xx-pro, rg34xx-sp, rg28xx), first or among the options. A
# device whose default.json names a candidate only builds with --test, or as a plain image on the candidate with
# --candidate.
#
# KIND:
#   paperplane  the custom menu, from PAPERPLANE_MENU (default ../paperplane-menu beside this one), built for the
#               device by its scripts/frontend.sh. --frontend DIR takes a folder already built instead.
#
# Before the image is built, the frontend's own check says the folder is current (scripts/frontend.sh verify FOLDER:
# for the menu, its zip packed from what its checkout gives now, every program it packs built from that checkout's
# commit). That runs here for the folder just built, and in tools/build_image.py for any --frontend folder inside a
# checkout with a scripts/frontend.sh; a folder outside any checkout is taken as it is.
#   diag        no frontend: the text menu only
#
# --rebuild (paperplane, without --frontend): quick (the default) the parts of the frontend that change; full
# everything from source; none pack what is already built (the menu builds again any part that is stale).
# --test KIT: a test kit (tests/kits/<name>): the test image, with the kit's test words, boot sequence, README and test
# files. On the RK3326 the text menu's image is always a test image.
# --dev-version N: a test image's version is 0.0.N (1-999, default 1); a plain image takes manifest/release.json's.
# --update-url URL: a test image's update server, http(s)://host[:port][/path]: the Stable index URL/paperplane.index,
# the Beta index URL/beta.index, the files under URL/ (tools/serve_updates.py); a plain image (and a test image
# without it) takes manifest/release.json's https URLs.
# --candidate: the plain image of a device with no default yet, on its candidate pair.
# --out: where the image, its .sha256 and its manifest go. Default work/images-NAME.
# --verify: builds the image twice, the second into a scratch folder, and compares them byte for byte.
#
# Environment: PAPERPLANE_MENU; the download cache's PP_DL and PP_OFFLINE (tools/fetch.py) reach the frontend's build.
set -eu

BASE=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)

usage() {
	sed -n '2,/^set -eu$/p' "$0" | sed -e '$d' -e 's/^# \{0,1\}//'
	exit 2
}

stop() {
	printf 'Stopped: %s\n' "$1" >&2
	exit 1
}

# choose TITLE DEFAULT OPTION...: prints the list, reads a number, sets CHOICE to it.
choose() {
	title=$1
	default=$2
	shift 2
	printf '\n%s:\n' "$title"
	n=0
	for option in "$@"; do
		n=$((n + 1))
		printf '  %d) %s\n' "$n" "$option"
	done
	while :; do
		printf 'Select [%s]: ' "$default"
		IFS= read -r CHOICE || exit 1
		[ -n "$CHOICE" ] || CHOICE=$default
		case $CHOICE in
		*[!0-9]*) ;;
		*) [ "$CHOICE" -ge 1 ] && [ "$CHOICE" -le "$n" ] && return 0 ;;
		esac
	done
}

KIND=
VERIFY=0
CANDIDATE=0
REBUILD=
OUT=
DEVICE=
FRONTEND=
KIT=
DEV_VERSION=
UPDATE_URL=

if [ $# -ge 2 ] && [ "$1" = --device ]; then
	DEVICE=$2
	shift 2
fi
if [ $# -eq 0 ]; then
	[ -t 0 ] || usage
	choose "Image" 1 "PaperPlane" "Diagnostic"
	case $CHOICE in 1) KIND=paperplane ;; 2) KIND=diag ;; esac
	if [ "$KIND" != diag ]; then
		choose "Rebuild" 1 "Quick" "Full" "None"
		case $CHOICE in 1) REBUILD=quick ;; 2) REBUILD=full ;; 3) REBUILD=none ;; esac
	fi
	printf '\n'
else
	KIND=$1
	shift
	while [ $# -gt 0 ]; do
		if [ "$1" = --verify ]; then
			VERIFY=1
			shift
			continue
		fi
		if [ "$1" = --candidate ]; then
			CANDIDATE=1
			shift
			continue
		fi
		[ $# -ge 2 ] || usage
		case $1 in
		--rebuild) REBUILD=$2 ;;
		--out) OUT=$2 ;;
		--device) DEVICE=$2 ;;
		--frontend) FRONTEND=$2 ;;
		--test) KIT=$2 ;;
		--dev-version) DEV_VERSION=$2 ;;
		--update-url) UPDATE_URL=$2 ;;
		*) usage ;;
		esac
		shift 2
	done
fi

[ -n "$DEVICE" ] || DEVICE=a10mini-v4
case $DEVICE in *[!a-z0-9-]* | '') usage ;; esac
[ -f "$BASE/devices/$DEVICE/device.json" ] || usage
case $KIND in paperplane | diag) ;; *) usage ;; esac
case $REBUILD in '' | quick | full | none) ;; *) usage ;; esac
if [ "$KIND" = diag ]; then
	[ -z "$REBUILD" ] || [ "$REBUILD" = none ] || stop "--rebuild: diag has no frontend to rebuild"
	[ -z "$FRONTEND" ] || stop "--frontend: diag has no frontend"
elif [ -n "$FRONTEND" ]; then
	[ -z "$REBUILD" ] || stop "--rebuild: --frontend takes a folder already built"
	[ -f "$FRONTEND/frontend.json" ] || stop "no frontend.json in $FRONTEND"
	FRONTEND=$(CDPATH='' cd -- "$FRONTEND" && pwd)
else
	[ -n "$REBUILD" ] || REBUILD=quick
fi
case $DEV_VERSION in *[!0-9]*) usage ;; esac
[ -z "$DEV_VERSION" ] || [ -n "$KIT" ] || stop "--dev-version goes with --test: a plain image takes manifest/release.json's version"
[ -z "$UPDATE_URL" ] || [ -n "$KIT" ] || stop "--update-url goes with --test: a plain image takes manifest/release.json's update URLs"
[ "$CANDIDATE" = 0 ] || [ -z "$KIT" ] || stop "--candidate goes without --test: a test image of such a device boots the candidate already"
if [ -n "$KIT" ]; then
	[ -f "$KIT/kit.json" ] || stop "no kit.json in $KIT"
	KIT=$(CDPATH='' cd -- "$KIT" && pwd)
fi

# The menu's checkout and its platform for the device's chip (its frontend.sh: PLATFORM, and DEVICE for an H700
# device other than its default, the RG SP).
REPO=
ENTRY=scripts/frontend.sh
if [ "$KIND" = paperplane ] && [ -z "$FRONTEND" ]; then
	REPO=${PAPERPLANE_MENU:-$BASE/../paperplane-menu}
	[ -f "$REPO/$ENTRY" ] || stop "no $ENTRY in $REPO"
	REPO=$(CDPATH='' cd -- "$REPO" && pwd)
fi
CHIP=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["chip"])' "$BASE/devices/$DEVICE/device.json")
MENU_DEVICE=
[ "$CHIP" != h700 ] || [ "$DEVICE" = rg-sp ] || MENU_DEVICE=$DEVICE

[ -n "$OUT" ] || OUT=$BASE/work/images-$DEVICE
WORK=$BASE/work/make-image/$DEVICE-$KIND
mkdir -p "$WORK" "$OUT"
OUT=$(CDPATH='' cd -- "$OUT" && pwd)

export PAPERPLANE_BASE="$BASE"
export PYTHONDONTWRITEBYTECODE=1
cd "$BASE"

# The menu's RetroArch steps need PaperPlane's Mesa and glvnd builds (the menu's README.md, "Build").
export MESA_TARBALL="${MESA_TARBALL:-$BASE/work/mesa-build/h700/mesa-install.tar.gz}"
export GLVND_DIR="${GLVND_DIR:-$BASE/work/h700-glvnd}" GL_BUILD_DIR="${GL_BUILD_DIR:-$BASE/work/gl-build-debs}"

# menu ARGS...: the menu's frontend.sh for the device's chip.
menu() {
	if [ -n "$MENU_DEVICE" ]; then
		PLATFORM=$CHIP DEVICE=$MENU_DEVICE sh "$REPO/$ENTRY" "$@"
	else
		PLATFORM=$CHIP sh "$REPO/$ENTRY" "$@"
	fi
}

if [ -n "$REPO" ]; then
	# The build's own output is shown as it comes; its exit status travels on the last line.
	{
		(cd "$REPO" && menu build "$REBUILD") 2>&1 && printf 'EXIT=0\n' || printf 'EXIT=failed\n'
	} | tee "$WORK/frontend.log" | sed '/^EXIT=/d'
	[ "$(tail -n 1 "$WORK/frontend.log")" = "EXIT=0" ] || stop "the $KIND frontend did not build"
	FRONTEND=$(sed -n 's/^FRONTEND_DIR=//p' "$WORK/frontend.log" | tail -n 1)
	[ -f "$FRONTEND/frontend.json" ] || stop "the $KIND frontend named no frontend folder"
	(cd "$REPO" && menu verify "$FRONTEND") || stop "the $KIND frontend is not current"
fi

# build WORK_DIR OUT_DIR: one run of the builder; sets IMAGE to the image it wrote.
build() {
	log=$1/build.log
	mkdir -p "$1" "$2"
	set -- --out "$2" --work-dir "$1"
	[ -z "$FRONTEND" ] || set -- "$@" --frontend "$FRONTEND"
	[ -z "$KIT" ] || set -- "$@" --test "$KIT"
	[ -z "$DEV_VERSION" ] || set -- "$@" --dev-version "$DEV_VERSION"
	[ -z "$UPDATE_URL" ] || set -- "$@" --update-url "$UPDATE_URL"
	[ "$CANDIDATE" = 0 ] || set -- "$@" --candidate
	if ! python3 -I tools/build_image.py --device "$DEVICE" "$@" >"$log" 2>&1; then
		cat "$log" >&2
		stop "the image builder refused"
	fi
	IMAGE=$(sed -n 's/^Image:    //p' "$log")
	[ -f "$IMAGE" ] || stop "the builder named no image"
}

build "$WORK/a" "$OUT"
FIRST=$IMAGE
cat "$WORK/a/build.log"

# --verify: the second build goes to a scratch folder of this script's own and is removed after the compare.
if [ "$VERIFY" = 1 ]; then
	rm -rf "$WORK/b-out"
	build "$WORK/b" "$WORK/b-out"
	cmp "$FIRST" "$IMAGE" || stop "two builds of the same inputs differ: $FIRST and $IMAGE"
	rm -rf "$WORK/b-out"
	printf 'Second build: identical\n'
fi

if [ -n "$REPO" ]; then
	(cd "$REPO" && menu check "$FIRST" "$WORK/a/rootfs") >"$WORK/check.log" 2>&1 ||
		{ cat "$WORK/check.log" >&2; stop "the $KIND frontend's checks found problems"; }
	printf 'Checks: passed (%s)\n' "$WORK/check.log"
fi

printf '\nImage:   %s\nSHA-256: %s\n' "$FIRST" "$(cut -d' ' -f1 "$FIRST.sha256")"
