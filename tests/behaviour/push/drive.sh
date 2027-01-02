# SPDX-License-Identifier: GPL-3.0-or-later
# Sourced by the scripts of tests/behaviour/test_push.py in a container: a stand-in root in /t/root and
# tools/device/pppush.sh run on it with the image's BusyBox (/bb/busybox) as the device's SSH would run it.
B=/bb/busybox
T=/t
ROOT=$T/root
export PP_PUSH_ROOT=$ROOT PP_PUSH_FACTS=$T/facts PP_PUSH_BB=$T/bb PP_PUSH_RUN=$T/run PP_PUSH_STABLE=0 PP_PUSH_SETTLE=0
say() { echo "@@ $*"; }

# Every program pppush.sh runs goes through this: it counts them, ends pppush.sh before the one numbered in "kill",
# keeps the stand-in mount table, and notes a change of the root while it is read-only.
wrapper() {
	cat >$T/bb <<'W'
#!/bb/busybox sh
# Two of a pipe run at once: the number is whose file is made first.
read -r n </t/count; n=$((${n:-0} + 1)); set -C
until { true >/t/n/$n; } 2>/dev/null; do n=$((n + 1)); done
set +C; echo $n >/t/count
read -r k sig </t/kill
if [ "$n" = "$k" ]; then read -r pid </t/pid; kill -$sig $pid; [ $sig != KILL ] || exit 1; fi
read -r _ _ _ mode </t/facts/mounts
case $1 in
mount)
	[ ! -e /t/mount-fails ] || { echo "mount: busy" >&2; exit 1; }
	case $3 in *rw) echo "/dev/root / ext4 rw" >/t/facts/mounts ;; *) echo "/dev/root / ext4 ro" >/t/facts/mounts ;; esac
	exit 0 ;;
df) [ ! -e /t/df ] || { cat /t/df; exit 0; } ;;
mv | ln | rm | cp | mkdir | rmdir)
	to="$*"
	[ "$1" != cp ] || for to; do :; done # reading is no change
	case "$mode $to" in ro*" /t/root/"*) echo "$*" >>/t/violations ;; esac ;;
esac
exec /bb/busybox "$@"
W
	chmod 755 $T/bb
}

build() { echo $1 >$ROOT/etc/paperplane-build-id; touch -d "2026-11-07 00:00:00" $ROOT/etc/paperplane-build-id; }

stand_in() {
	mkdir -p $T/facts $T/run/paperplane $ROOT/etc $ROOT/usr/sbin $ROOT/lib/paperplane $ROOT/mnt/games \
		"$ROOT/frontend/paperplane/Beetle PCE Fast"
	echo "root=/dev/mmcblk0p2 rootfstype=ext4 ro frontend=paperplane" >$T/facts/cmdline
	echo "/dev/root / ext4 ro" >$T/facts/mounts
	build pp-00000001
	printf "PP_DEVICE='rg35xx-sp'\n" >$ROOT/etc/paperplane-device
	printf 'VERSION=0.2.0\nCHIP=h700\n' >$ROOT/etc/paperplane-release
	echo first >$ROOT/usr/sbin/tool; chmod 755 $ROOT/usr/sbin/tool
	echo script >$ROOT/lib/paperplane/part.sh
	echo preset >"$ROOT/frontend/paperplane/Beetle PCE Fast/a b.cfg"
	ln -s /mnt/games/Roms $ROOT/roms
	ln -s ../mnt/games $ROOT/usr/games
	touch -d "2026-11-07 00:00:00" $ROOT/usr/sbin/tool $ROOT/lib/paperplane/part.sh "$ROOT/frontend/paperplane/Beetle PCE Fast/a b.cfg"
	mkdir $T/n; echo 0 >$T/count; echo "0 KILL" >$T/kill
	: >$T/violations
	wrapper
}

# payload NAME PATH TEXT...: a push's files and their list, kept in /t/p/NAME.
payload() {
	P=$T/p/$1; shift
	mkdir -p $P/files
	while [ $# -gt 0 ]; do
		case $1 in */*) mkdir -p "$P/files/${1%/*}" ;; esac
		echo "$2" >"$P/files/$1"; chmod 755 "$P/files/$1"
		shift 2
	done
	(cd $P/files && $B find . -type f | $B sed 's|^\./||' | $B sort | $B tr '\n' '\0' | $B xargs -0 $B sha256sum) >$P/sums
}

# send PAYLOAD ARGS...: one command as tools/push.py sends it ("-": no files). Its output is in /t/out, its status in RC.
N=0
send() {
	N=$((N + 1))
	W=$T/run/paperplane-push.$N
	mkdir -p $W
	[ "$1" = - ] || cp -a $T/p/$1/. $W/
	cp /td/pppush.sh $W/
	shift
	rm -rf $T/n; mkdir $T/n; echo 0 >$T/count
	# Until everything it started has ended: a killed one's last program may still run.
	{ $B sh -c 'echo $$ >/t/pid; exec /bb/busybox sh "$@"' sh $W/pppush.sh "$@"; echo $? >$T/rc; } 2>&1 | cat >$T/out
	read -r RC <$T/rc
	COUNT=$(ls $T/n | $B wc -l)
	read -r _ _ _ MODE <$T/facts/mounts
}
stop_at() { echo "$1 ${2:-KILL}" >$T/kill; }

# Everything about the root but its folders' times.
tree() {
	(cd $ROOT && $B find . -type d | $B sort | $B tr '\n' '\0' | $B xargs -0 $B stat -c '%n %A %u:%g'
	 $B find . ! -type d | $B sort >$T/names
	 $B tr '\n' '\0' <$T/names | $B xargs -0 $B stat -c '%N %A %u:%g %s %Y %h %i'
	 $B find . -type f | $B sort | $B tr '\n' '\0' | $B xargs -0 $B sha256sum)
}
