# SPDX-License-Identifier: GPL-3.0-or-later
# Sourced by tools/dev: the emulator (tools/devenv/emulate/emulate.py) in a container with a name of this checkout's,
# with the computer's display and, on 127.0.0.1 only, the port of its SSH server. The commands for a running emulator
# run in its container.
_name=pp-emulator-$(printf %s "$ROOT" | dev_sha256 | cut -c1-8)
_port=2222 _window=1 _image= _next= _back=
for _a in "$@"; do
	case $_next in port) _port=$_a ;; image) _image=$_a ;; esac
	_next=
	case $_a in --ssh-port) _next=port ;; --ssh-port=*) _port=${_a#*=} ;; --image) _next=image ;; --image=*) _image=${_a#*=} ;; --headless) _window= ;; --background) _window= _back=1 ;; esac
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
keys | pad | screenshot | ssh | stop)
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
	if [ -n "$_back" ] && [ -z "${PP_EMULATE_LOG:-}" ]; then
		# This command again, in a session of its own (a Mac has no setsid), so it outlives the terminal. Its messages are
		# shown until it says that it is ready.
		export PP_EMULATE_LOG="$ROOT/work/emulate/emulator.log"
		install -d "$ROOT/work/emulate"
		_own=$(command -v setsid) || _own=
		nohup $_own sh "$ROOT/tools/dev" emulate "$@" </dev/null >"$PP_EMULATE_LOG" 2>&1 &
		_pid=$! _seen=0
		trap 'docker exec "$_name" python3 -I "$ENVDIR/emulate/emulate.py" stop >/dev/null 2>&1 ||
			kill -TERM "$_pid" 2>/dev/null; exit 130' INT TERM HUP
		while :; do
			_alive=1
			kill -0 "$_pid" 2>/dev/null || _alive=
			_lines=$(wc -l <"$PP_EMULATE_LOG")
			[ "$_lines" -le "$_seen" ] || sed -n "$((_seen + 1)),$((_lines))p" "$PP_EMULATE_LOG" >&2
			_seen=$((_lines))
			! grep -q '^== ready: ' "$PP_EMULATE_LOG" || exit 0
			[ -n "$_alive" ] || break
			sleep 1
		done
		_rc=0
		wait "$_pid" || _rc=$?
		[ "$_rc" != 0 ] || _rc=1 # it ended before it was ready
		exit "$_rc"
	fi
	DEV_ARGS="$DEV_ARGS --name $_name -p 127.0.0.1:$_port:$_port"
	# The X server's socket for DISPLAY=:N or :N.S; a Wayland desktop has one too.
	_x=${DISPLAY:-}
	_x=/tmp/.X11-unix/X$(printf %s "${_x#:}" | cut -d. -f1)
	# The sound server's: WSL's, or the desktop's (PulseAudio, or PipeWire in its place).
	_pa=${PULSE_SERVER:-}
	_pa=${_pa#unix:}
	[ -n "$_pa" ] || _pa=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/pulse/native
	if [ -n "$_window" ] && [ -z "$DEV_MAC" ]; then
		# Linux's controllers. WSL has none: Windows reads them (xinput.ps1).
		[ ! -d /dev/input ] || DEV_INPUT=1
		_ps=/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe
		if [ -x "$_ps" ] && command -v wslpath >/dev/null; then
			while kill -0 $$ 2>/dev/null; do
				if docker exec "$_name" test -S /run/pp-emulate/pad.sock 2>/dev/null; then
					"$_ps" -NoProfile -ExecutionPolicy Bypass -File "$(wslpath -w "$ENVDIR/emulate/xinput.ps1")" </dev/null |
						docker exec -i "$_name" python3 -I "$ENVDIR/emulate/emulate.py" pad -
					break
				fi
				sleep 1
			done </dev/null >/dev/null 2>&1 &
		fi
	fi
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
	elif [ -S "$_x" ]; then
		if grep -qs 'rdp_allocate_shared_memory: Failed' /mnt/wslg/weston.log; then
			echo "note: WSL's display started with a fault, and the window may stay black. If so: tools/dev emulate stop," >&2
			echo "      then \"wsl --shutdown\" in Windows, which ends every distro, and start again" >&2
		fi
		# The computer's own name, so the X server's cookie (Xauthority) is the one looked up.
		DEV_ARGS="$DEV_ARGS -v $_x:$_x -e DISPLAY=$DISPLAY --hostname $(uname -n)"
		_xa=${XAUTHORITY:-$HOME/.Xauthority}
		[ ! -f "$_xa" ] || DEV_ARGS="$DEV_ARGS -v $_xa:/run/pp-xauthority:ro -e XAUTHORITY=/run/pp-xauthority"
		if [ -S "$_pa" ]; then
			DEV_ARGS="$DEV_ARGS -v $_pa:/run/pp-pulse -e PULSE_SERVER=unix:/run/pp-pulse"
			_pc=${XDG_CONFIG_HOME:-$HOME/.config}/pulse/cookie
			[ ! -f "$_pc" ] || DEV_ARGS="$DEV_ARGS -v $_pc:/run/pp-pulse-cookie:ro -e PULSE_COOKIE=/run/pp-pulse-cookie"
		fi
	fi
	;;
esac
dev_ready
dev_run python3 -I "$ENVDIR/emulate/emulate.py" "$@"
