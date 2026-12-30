# SPDX-License-Identifier: GPL-3.0-or-later
# Sourced by tools/dev: the emulator (tools/devenv/emulate/emulate.py) in a container with a name of this checkout's,
# with the computer's display and, on 127.0.0.1 only, the port of its SSH server. The commands for a running emulator
# run in its container.
_name=pp-emulator-$(printf %s "$ROOT" | dev_sha256 | cut -c1-8)
_port=2222 _window=1 _image= _next=
for _a in "$@"; do
	case $_next in port) _port=$_a ;; image) _image=$_a ;; esac
	_next=
	case $_a in --ssh-port) _next=port ;; --ssh-port=*) _port=${_a#*=} ;; --image) _next=image ;; --image=*) _image=${_a#*=} ;; --headless) _window= ;; esac
done
case $_port in '' | *[!0-9]*) dev_die "--ssh-port $_port: not a number" ;; esac
DEV_ARGS=${DEV_ARGS:-}
# An image anywhere on the computer, for reading only.
case $_image in
'') ;;
*[[:space:]]*) dev_die "--image $_image: a path without spaces" ;;
/*) [ ! -f "$_image" ] || DEV_ARGS="$DEV_ARGS -v $_image:$_image:ro" ;;
*) [ "$(pwd -P)" = "$ROOT" ] || dev_die "--image $_image: give the whole path, or run this in $ROOT" ;;
esac
emulator_runs() { [ -n "$(docker ps -q --filter "name=^$_name\$" 2>/dev/null)" ]; }

case ${1:-} in
-h | --help | help) ;;
keys | screenshot | ssh | stop)
	command -v docker >/dev/null || dev_die "Docker is not installed: docs/development.md"
	emulator_runs || dev_die "no emulator is running: tools/dev emulate"
	_tty=
	! { [ -t 0 ] && [ -t 1 ]; } || _tty=-t
	_rc=0
	docker exec -i $_tty "$_name" python3 -I "$ENVDIR/emulate/emulate.py" "$@" || _rc=$?
	# The container ends with the emulator, and "stop" with the container: 1 and 2 are its own errors.
	case $1$_rc in
	stop1 | stop2) ;;
	stop*)
		docker wait "$_name" >/dev/null 2>&1 || :
		_rc=0
		;;
	esac
	exit "$_rc"
	;;
reset) ! emulator_runs || dev_die "the emulator is running: tools/dev emulate stop" ;;
'' | start | -*)
	! emulator_runs || dev_die "an emulator is already running: tools/dev emulate stop"
	DEV_ARGS="$DEV_ARGS --name $_name -p 127.0.0.1:$_port:$_port"
	_wl=${WAYLAND_DISPLAY:-}
	case $_wl in '' | /*) ;; *) _wl=${XDG_RUNTIME_DIR:-}/$_wl ;; esac
	if [ -z "$_window" ]; then
		:
	elif [ -n "$DEV_MAC" ]; then
		# No program in a container can open a window on a Mac. macOS shows a VNC screen by itself, and asks for a
		# password unless the address has it. The port is not 5900, the Mac's own.
		_vnc=${PP_VNC_PORT:-5905}
		PP_VNC_PASSWORD=$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')
		export PP_VNC_PASSWORD
		DEV_ARGS="$DEV_ARGS -p 127.0.0.1:$_vnc:5900 -e PP_VNC_PASSWORD"
		_url=vnc://:$PP_VNC_PASSWORD@127.0.0.1:$_vnc
		echo "== the emulator's window: $_url" >&2
		while kill -0 $$ 2>/dev/null; do
			if docker exec "$_name" test -S /run/pp-emulate/qmp.sock 2>/dev/null; then
				open "$_url"
				break
			fi
			sleep 1
		done </dev/null >/dev/null &
	elif [ -S "$_wl" ]; then
		DEV_ARGS="$DEV_ARGS -v $_wl:/run/pp-wayland -e WAYLAND_DISPLAY=/run/pp-wayland -e XDG_RUNTIME_DIR=/tmp"
	elif [ -n "${DISPLAY:-}" ] && [ -d /tmp/.X11-unix ]; then
		# The computer's own name, so the X server's cookie (Xauthority) is the one looked up.
		DEV_ARGS="$DEV_ARGS -v /tmp/.X11-unix:/tmp/.X11-unix:ro -e DISPLAY=$DISPLAY --hostname $(uname -n)"
		_xa=${XAUTHORITY:-$HOME/.Xauthority}
		[ ! -f "$_xa" ] || DEV_ARGS="$DEV_ARGS -v $_xa:/run/pp-xauthority:ro -e XAUTHORITY=/run/pp-xauthority"
	fi
	;;
esac
dev_ready
dev_run python3 -I "$ENVDIR/emulate/emulate.py" "$@"
