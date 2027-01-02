#!/bin/sh
# The dev container's entry point: runs the command as root, as the SDK containers do, then gives everything in the
# build folders back to the user who started it (on a Linux host root's files stay root's, and an archive that root
# unpacks keeps its own owners) and empties the run's temporary folder. A signal goes to the command as well
# (TINI_KILL_PROCESS_GROUP); this shell waits for the command's end, ends what it left running, and still does its part.
stopped=
trap 'stopped=1' INT TERM HUP
"$@"
rc=$?
trap '' INT TERM HUP
if [ -n "$stopped" ]; then
	# Most build scripts stop their own containers: 5 s for that. Two processes are PID 1 and this shell.
	for _ in 1 2 3 4 5; do
		set -- /proc/[0-9]*
		[ $# -gt 2 ] || break
		sleep 1
	done
	# A container whose docker command is still there would build on without it.
	for p in /proc/[0-9]*/cmdline; do
		name=$(tr '\0' '\n' 2>/dev/null <"$p" | sed -n '1{/docker$/!q;};/^--name$/{n;p;q;}')
		[ -z "$name" ] || docker stop -t 0 "$name" >/dev/null 2>&1
	done
	kill -KILL -1 2>/dev/null
fi
case ${TMPDIR:-} in /tmp/paperplane-dev-*/*) find "$TMPDIR" -xdev -mindepth 1 -delete 2>/dev/null ;; esac
if [ -n "${PP_DEV_UID:-}" ] && [ "$PP_DEV_UID" != 0 ]; then
	for d in $PP_DEV_OWNED; do
		find "$d" -xdev ! -uid "$PP_DEV_UID" -exec chown -h "$PP_DEV_UID:$PP_DEV_GID" {} + 2>/dev/null
	done
fi
exit "$rc"
