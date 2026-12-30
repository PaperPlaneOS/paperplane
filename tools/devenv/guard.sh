# SPDX-License-Identifier: GPL-3.0-or-later
# Runs (bash) in a container of its own beside a dev command on an x86-64 computer: puts the kernel's arm64
# registration back when it disappears, and says when that was. Ends when its input closes.
#   guard.sh BINFMT_FOLDER INTERPRETER
dir=$1 qemu=$2
magic='\x7fELF\x02\x01\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x02\x00\xb7\x00'
mask='\xff\xff\xff\xff\xff\xff\xff\x00\xff\xff\xff\xff\xff\xff\xff\xff\xfe\xff\xff\xff'
while :; do
	if [ ! -e "$dir/qemu-aarch64" ]; then
		at=$(date -u +%H:%M:%S)
		# Two guards may both see it gone: the second one's write fails and nothing is lost.
		if printf '%s' ":qemu-aarch64:M::$magic:$mask:$qemu:POCF" 2>/dev/null >"$dir/register"; then
			cat >&2 <<-EOF

				tools/dev: $at UTC: the kernel's arm64 emulation was removed and has been put back.
				  Another WSL distro started or stopped: every distro shares one kernel, and systemd clears this list.
				  A step that ran at that moment may fail with "Exec format error" (error 126 or 127). That is not a
				  fault in the build: run the same command again, and leave other distros alone while it runs.

			EOF
		elif [ ! -e "$dir/qemu-aarch64" ]; then
			echo "tools/dev: $at UTC: the kernel's arm64 emulation is gone and could not be put back" >&2
			exit 1
		fi
	fi
	# A timeout is above 128; the end of the input is 1.
	read -r -t 0.05 _
	[ $? -gt 128 ] || exit 0
done
