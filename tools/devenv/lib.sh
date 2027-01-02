# Sourced by tools/dev (POSIX sh, on the computer): the container's image, its mounts and how a command runs in it.
MENU=${PAPERPLANE_MENU:-$ROOT/../paperplane-menu}
[ ! -d "$MENU" ] || MENU=$(CDPATH='' cd -- "$MENU" && pwd -P)
CACHE=${PP_CACHE:-$HOME/.cache/paperplane}
DL=${PP_DL:-$HOME/.cache/paperplane}
# The scripts mount their temporary folders into containers, so the folder has one path here and in the container. Each
# run has its own in it, removed at its end: two runs at once do not touch each other's.
DEV_TMP=/tmp/paperplane-dev-$(id -u)
DEV_RUN=$DEV_TMP/$$
# On a Mac, Docker runs in a virtual machine of its own (Docker Desktop, for example), which has the arm64 emulation, if
# any is needed, and gives the files that containers make to the user.
DEV_MAC=
[ "$(uname -s)" != Darwin ] || DEV_MAC=1
# What a first build of one device takes on disk, with its caches and Docker images.
DEV_DISK_GB=30

dev_die() {
	echo "tools/dev: $*" >&2
	exit 1
}

# A Mac may have only shasum.
dev_sha256() {
	if command -v sha256sum >/dev/null; then sha256sum; else shasum -a 256; fi
}

# The image is named by what it is made from, so a change makes a new one and an old checkout keeps its own.
dev_image() {
	echo "paperplane-dev:$(cat "$ENVDIR/Dockerfile" "$ENVDIR/entry.sh" "$ENVDIR"/cross/* | dev_sha256 | cut -c1-12)"
}

# arm64 programs run through QEMU's user emulation on an x86-64 computer, registered with the kernel. The registration
# is lost when the kernel restarts, and on WSL also whenever another distro starts or stops: all distros share one
# kernel, and systemd-binfmt clears the whole list. So it is looked for before every command, and dev_guard watches it
# while one runs.
BINFMT=tonistiigi/binfmt@sha256:400a4873b838d1b89194d982c45e5fb3cda4593fbfd7e08a02e76b03b21166f0
dev_arm64() {
	[ -z "$DEV_MAC" ] || return 0
	case $(uname -m) in aarch64 | arm64) return 0 ;; esac
	[ ! -e /proc/sys/fs/binfmt_misc/qemu-aarch64 ] || return 0
	echo "== registering arm64 emulation with the kernel (until it restarts)" >&2
	docker run --rm --privileged "$BINFMT" --install arm64 >/dev/null 2>&1 ||
		dev_die "could not register arm64 emulation (docker run --privileged $BINFMT --install arm64)"
}

# Beside a command: puts the registration back within a fraction of a second and prints when it was lost. A program
# started in that moment still fails, so a build can still break; the message says why. It ends with this shell (its
# input closes) or with the command.
dev_guard() {
	GUARD=
	[ -z "$DEV_MAC" ] || return 0
	case $(uname -m) in aarch64 | arm64) return 0 ;; esac
	# An ended shell that nobody has waited for yet (state Z) counts as ended. The loop holds no output open.
	while read -r _s <"/proc/$$/stat" && case $_s in *") Z "*) false ;; esac; do sleep 1; done 2>/dev/null |
		docker run --rm -i --init --privileged --network none --entrypoint bash \
		"$IMAGE" -c "mount -t binfmt_misc none /proc/sys/fs/binfmt_misc 2>/dev/null
$(cat "$ENVDIR/guard.sh")" guard /proc/sys/fs/binfmt_misc /opt/binfmt/qemu-aarch64 >/dev/null &
	GUARD=$!
}

dev_ready() {
	_stop=
	_found=$(DEV_FOR=$cmd sh "$ROOT/tools/dev" check) || _stop=1
	case $_stop$cmd in
	1* | build | test) printf '%s\n' "$_found" | awk '/^  (MISSING|LOW) / { n = 2 } n-- > 0' >&2 ;;
	esac
	[ -z "$_stop" ] || dev_die "$cmd needs what is missing above"
	# What a command that was stopped left: only empty folders, and only of shells that are gone.
	for _d in "$DEV_TMP"/*; do kill -0 "${_d##*/}" 2>/dev/null || rmdir "$_d" 2>/dev/null || :; done
	mkdir -p "$DEV_RUN" "$CACHE" "$DL"
	dev_arm64
	IMAGE=$(dev_image)
	docker image inspect "$IMAGE" >/dev/null 2>&1 || {
		echo "== making $IMAGE (once)" >&2
		# A download can fail once: finished steps are kept, so another try goes on from there. Another command may
		# have made the image at the same moment.
		_n=1
		until docker build -q -t "$IMAGE" "$ENVDIR" >&2 || docker image inspect "$IMAGE" >/dev/null 2>&1; do
			[ "$_n" -lt 3 ] || dev_die "could not make the container $IMAGE"
			_n=$((_n + 1))
			echo "== that failed; try $_n of 3" >&2
			sleep 10
		done
	}
}

# dev_run [-- DOCKER_ARGS... --] COMMAND...
dev_run() {
	set -- "$IMAGE" "$@"
	[ ! -d "$MENU" ] || set -- -v "$MENU:$MENU" -e PAPERPLANE_MENU="$MENU" "$@"
	# A worktree's .git names the main checkout's.
	for _r in "$ROOT" "$MENU"; do
		_g=$(git -C "$_r" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || continue
		case $_g in "$_r"/*) ;; *) set -- -v "$_g:$_g" "$@" ;; esac
	done
	[ ! -d "$HOME/.config/paperplane" ] || set -- -v "$HOME/.config/paperplane:$HOME/.config/paperplane:ro" "$@"
	# The input devices (13), also those that are plugged in later, for reading only.
	[ -z "${DEV_INPUT:-}" ] || set -- -v /dev/input:/dev/input:ro --device-cgroup-rule 'c 13:* r' "$@"
	[ "$DL" = "$CACHE" ] || set -- -v "$DL:$DL" "$@"
	! { [ -t 0 ] && [ -t 1 ]; } || set -- -t "$@"
	for _v in JOBS PP_CROSS PP_OFFLINE PP_NONCOMMERCIAL PP_ART_BOOK_NEXT PP_PIXEL REPRO OUT_ROOT LIBS_MANIFEST DEVICES; do
		eval "[ -z \"\${$_v:-}\" ]" || set -- -e "$_v" "$@"
	done
	# tools/pkg.py has a name of its own for it.
	[ -z "${JOBS:-}" ] || set -- -e PP_JOBS="${PP_JOBS:-$JOBS}" "$@"
	# The host's network, as tests reach the ports of containers they start; not for a command with a port of its own.
	case " ${DEV_ARGS:-} " in *" -p "* | *" --network "*) ;; *) DEV_ARGS="${DEV_ARGS:-} --network host" ;; esac
	_owned="$ROOT $MENU $CACHE $DL"
	[ -z "$DEV_MAC" ] || _owned=
	dev_guard
	# In the background, with this shell waiting: so a signal sent to tools/dev alone also reaches the container, and
	# tools/dev ends after it. Ctrl-C in a terminal reaches both by itself. A shell gives a background command /dev/null
	# for standard input before it looks at "<&0", so this goes through another number.
	exec 3<&0
	docker run --rm -i --init --ulimit core=0 $DEV_ARGS -v /var/run/docker.sock:/var/run/docker.sock \
		-v "$ROOT:$ROOT" -v "$CACHE:$CACHE" -v "$DEV_RUN:$DEV_RUN" -w "$ROOT" -e TINI_KILL_PROCESS_GROUP=1 \
		-e HOME="$HOME" -e TMPDIR="$DEV_RUN" -e PP_CACHE="$CACHE" -e PP_DL="$DL" \
		-e PP_DEV_UID="$(id -u)" -e PP_DEV_GID="$(id -g)" -e PP_DEV_OWNED="$_owned" "$@" <&3 3<&- &
	_pid=$!
	exec 3<&-
	trap 'kill -TERM "$_pid" 2>/dev/null' TERM HUP
	if [ -t 0 ] || [ -t 1 ] || [ -t 2 ]; then trap : INT; else trap 'kill -INT "$_pid" 2>/dev/null' INT; fi
	while :; do
		_rc=0
		wait "$_pid" || _rc=$?
		# A signal ends the wait, not the container.
		kill -0 "$_pid" 2>/dev/null || break
	done
	trap - INT TERM HUP
	rmdir "$DEV_RUN" 2>/dev/null || :
	[ -z "$GUARD" ] || kill "$GUARD" 2>/dev/null || :
	return "$_rc"
}
