# tools/dev check: what this computer lacks, each with its fix. Looks only: it starts no container and writes nothing.
# Every other command that needs Docker looks here first (dev_ready), and stops at a MISSING line but not at a LOW one.
_bad=0
ok() { printf '  ok       %s\n' "$*"; }
note() { printf '  note     %s\n' "$*"; }
missing() {
	_bad=$((_bad + 1))
	printf '  MISSING  %s\n           fix: %s\n' "$1" "$2"
}
low() { printf '  LOW      %s\n           fix: %s\n' "$1" "$2"; }
[ $# = 0 ] || usage
WSL=
[ ! -e /proc/sys/fs/binfmt_misc/WSLInterop ] && [ -z "${WSL_DISTRO_NAME:-}" ] || WSL=1

case $(uname -s) in
Linux) ok "Linux $(uname -m)${WSL:+, in WSL}" ;;
Darwin) ok "macOS $(uname -m)" ;;
*) missing "Linux, macOS or WSL2 (this system: $(uname -s))" "on Windows, use tools\\dev.ps1 (docs/development.md)" ;;
esac
case $(uname -m) in
x86_64 | amd64 | aarch64 | arm64) ;;
*) missing "an x86-64 or arm64 processor (this one: $(uname -m))" "use another computer" ;;
esac
case $(uname -r) in
*-Microsoft) missing "WSL 2 (this distro is WSL 1)" "in Windows: wsl --set-version ${WSL_DISTRO_NAME:-DISTRO} 2" ;;
esac

# A Mac without Apple's developer tools has a git that only offers to install them.
if [ -n "$DEV_MAC" ] && ! xcode-select -p >/dev/null 2>&1; then
	missing "git" "xcode-select --install"
elif command -v git >/dev/null; then
	ok "git"
else
	missing "git" "install your distribution's git package"
fi
if ! command -v docker >/dev/null && [ -n "$DEV_MAC" ]; then
	missing "Docker" "install Docker Desktop and open it: https://docs.docker.com/desktop/setup/install/mac-install/"
elif ! command -v docker >/dev/null; then
	missing "Docker" "install Docker Engine: https://docs.docker.com/engine/install/ (Debian, Ubuntu: apt install docker.io docker-buildx)"
elif _v=$(docker version --format '{{.Server.Version}}' 2>&1); then
	ok "Docker $_v"
	if docker buildx version >/dev/null 2>&1; then ok "Docker's buildx"; else
		missing "Docker's buildx" "install the package docker-buildx (docker-buildx-plugin from Docker's own repository)"
	fi
	docker image inspect "$(dev_image)" >/dev/null 2>&1 && ok "the container $(dev_image)" ||
		note "the container $(dev_image) is not made yet: the first command makes it"
else
	case $_v in
	*"permission denied"*) missing "permission to use Docker" "sudo usermod -aG docker $(id -un), then log out and in" ;;
	*)
		_fix="start it: sudo systemctl enable --now docker"
		[ -z "$DEV_MAC" ] || _fix="open Docker Desktop, and wait until it says that it runs"
		missing "an answer from Docker: $(printf %s "$_v" | tail -n 1)" "$_fix"
		;;
	esac
fi

if [ -f "$MENU/scripts/frontend.sh" ]; then
	ok "the menu's checkout: $MENU"
elif [ "${DEV_FOR:-build}" != build ] && [ "$DEV_FOR" != test ]; then
	note "no menu's checkout at $MENU: a build and the tests need it"
else
	missing "the menu's checkout at $MENU" \
		"git clone https://github.com/PaperPlaneOS/paperplane-menu.git $MENU (or set PAPERPLANE_MENU)"
fi
case $ROOT$MENU$CACHE$DL in
*[[:space:]]*) missing "paths without spaces ($ROOT, $MENU, $CACHE)" "move the checkouts or the cache" ;;
esac
case $ROOT in
/mnt/[a-z]/*) missing "a checkout in Linux's own file system ($ROOT is a Windows drive)" "clone again under $HOME" ;;
esac

# df on the nearest folder that exists.
_d=$CACHE
while [ ! -d "$_d" ]; do _d=$(dirname "$_d"); done
for _p in "$ROOT" "$_d"; do
	_free=$(($(df -Pk "$_p" | awk 'END { print $4 }') / 1048576))
	if [ "$_free" -ge "$DEV_DISK_GB" ]; then
		ok "$_free GB free at $_p"
	elif [ -d "$ROOT/work/dev-build" ] && [ "$_free" -ge 5 ]; then
		note "$_free GB free at $_p: a first build needs $DEV_DISK_GB GB, a later one little"
	else
		low "$DEV_DISK_GB GB of free disk for a first build ($_free GB at $_p)" "make room, or tools/dev clean"
	fi
done
_mem=
if [ -n "$DEV_MAC" ]; then
	# What counts is Docker's share, in bytes; nothing when Docker does not answer.
	_mem=$(docker info --format '{{.MemTotal}}' 2>/dev/null) || _mem=
	case $_mem in '' | 0 | *[!0-9]*) _mem= ;; *) _mem=$((_mem / 1073741824)) ;; esac
	_fix="give Docker more: Docker Desktop, Settings, Resources, Memory"
	note "Docker keeps its images on a disk of its own: Docker Desktop, Settings, Resources, Disk usage limit"
elif [ -r /proc/meminfo ]; then
	_mem=$(($(awk '/^MemTotal/ { print $2 }' /proc/meminfo) / 1048576))
	_fix="${WSL:+raise memory= in %UserProfile%\\.wslconfig, or }build with fewer jobs: JOBS=2 tools/dev build ..."
fi
if [ -n "$_mem" ]; then
	if [ "$_mem" -ge 7 ]; then
		ok "$_mem GB of memory"
	else
		low "8 GB of memory ($_mem GB here)" "$_fix"
	fi
fi
case $DEV_MAC$(uname -m) in
x86_64 | amd64)
	if [ -e /proc/sys/fs/binfmt_misc/qemu-aarch64 ]; then
		ok "arm64 emulation is registered"
	else
		note "arm64 emulation is not registered: each command registers it (Docker runs one privileged container)"
	fi
	;;
esac
[ -z "$WSL" ] || note "do not start or stop another WSL distro during a build (docs/development.md)"
[ -f "${PP_SS_ENV:-$HOME/.config/paperplane/screenscraper.env}" ] ||
	note "no ScreenScraper key: images are built without the Scraper"

if [ "$_bad" = 0 ]; then
	echo "Ready."
else
	echo "$_bad missing."
	exit 1
fi
