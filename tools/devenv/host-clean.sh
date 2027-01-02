# tools/dev clean [--cache] [--yes]: shows what the development environment made here, with sizes, asks, removes it.
# The caches (downloads and packages) stay unless --cache is given.
_cache= _yes=
for _a in "$@"; do
	case $_a in --cache) _cache=1 ;; --yes) _yes=1 ;; *) usage ;; esac
done
size() { du -sh "$1" 2>/dev/null | cut -f1; }

# Only folders the two repositories' .gitignore files name, and this tool's own temporary folder.
set --
for _d in "$ROOT/work" "$ROOT/dist" "$MENU/out" "$DEV_TMP" "$CACHE/cross"; do [ ! -e "$_d" ] || set -- "$@" "$_d"; done
[ "$DL" = "$CACHE" ] || _dl=$DL/sha256
[ "$DL" = "$CACHE" ] || _dl="$_dl $DL/releases"
for _d in "$CACHE/sha256" "$CACHE/build" "$CACHE/releases" "$CACHE/push" ${_dl:-}; do
	[ -d "$_d" ] || continue
	if [ -n "$_cache" ]; then set -- "$@" "$_d"; else echo "  kept     $(size "$_d")	$_d (--cache removes it)"; fi
done
for _d in "$@"; do
	if [ -L "$_d" ]; then echo "  remove   link	$_d (what it points to stays)"; else echo "  remove   $(size "$_d")	$_d"; fi
done
_images=
if command -v docker >/dev/null && docker info >/dev/null 2>&1; then
	_images=$(docker image ls --format '{{.Repository}}:{{.Tag}}' | grep -E '^(paperplane-dev|pp-sdk-[a-z0-9-]+|pp-emulate-cc|a10cfw-[a-z]+):' || :)
	for _i in $_images; do
		echo "  remove   $(docker image ls --format '{{.Size}}' "$_i")	Docker image $_i"
	done
	_busy=$(docker ps --format '{{.Image}}' | grep -E '^(paperplane-dev|pp-sdk-)' || :)
	[ -z "$_busy" ] || dev_die "a container of the development environment is running; nothing was removed"
else
	echo "  note     Docker does not answer: its images are not looked at"
fi
[ $# -gt 0 ] || [ -n "$_images" ] || { echo "Nothing to remove."; return 0 2>/dev/null || exit 0; }
if [ -z "$_yes" ]; then
	[ -t 0 ] || dev_die "nothing was removed: answer needed (or --yes)"
	printf 'Remove these? Built images and test logs go too. [y/N] '
	read -r _r
	case $_r in y | Y | yes) ;; *) echo "Nothing was removed."; exit 0 ;; esac
fi
for _d in "$@"; do
	# The download cache's files are read-only; their folders are not.
	rm -rf "$_d" || dev_die "could not remove $_d"
done
# shellcheck disable=SC2086
[ -z "$_images" ] || docker image rm $_images >/dev/null
echo "Done. Docker's build cache may hold more: docker builder prune"
