# What every libretro core's build shares (packages/libretro-*/build.sh source it), in the glibc SDK, set retroarch
# (Debian trixie, GCC 14, glibc 2.41, the roots' own): each core from its pinned tarballs (/dl), with the chip's CPU
# flag from PP_CPU (the recipe's build.chips: -mcpu=cortex-a35 for the RK3326, -mcpu=cortex-a53 for the H700; a name
# no makefile reads, kept in an unexported CPU here), by the project's own libretro makefile and its unix target.
# Written for this repository; no other frontend's build files are used.
# Each core's full build output is in /out/<name>.log (a record, beside the core).
set -eu
J=${JOBS:-$(nproc)}
CPU=${PP_CPU:?}

# Unpacks archive glob $2 of /dl into /build/$1.
unpack() {
  rm -rf "/build/$1" && mkdir -p "/build/$1"
  tar xzf /dl/$2 -C "/build/$1" --strip-components=1
}
# A pinned submodule: archive glob $2 into /build/$1/$3.
sub() {
  rm -rf "/build/$1/$3" && mkdir -p "/build/$1/$3"
  tar xzf /dl/$2 -C "/build/$1/$3" --strip-components=1
}
# Runs the build, keeps the log, fails with its tail.
run() { # name, then the command
  n=$1; shift
  if ! "$@" > "/out/$n.log" 2>&1; then tail -40 "/out/$n.log"; echo "FAILED $n"; exit 1; fi
}
# The flag must reach the compiler: at least one compile line with it, none without it.
check_flag() { # name
  lines=$(grep -E '(^| |/)(gcc|g\+\+|cc|c\+\+)( .*)? -c ' "/out/$1.log" || true)
  with=$(printf '%s\n' "$lines" | grep -c -- "$CPU" || true)
  without=$(printf '%s\n' "$lines" | grep -v '^$' | grep -vc -- "$CPU" || true)
  echo "$1: compile lines with $CPU: $with, without: $without"
  [ "$with" -gt 0 ] && [ "$without" = 0 ] || { echo "FAILED $1: flag check"; exit 1; }
}
put() { # built file, the core's name
  cp "$1" "/out/$2"
  strip -s "/out/$2"
  printf '%s: ' "$2"; readelf -d "/out/$2" | awk '/NEEDED/{printf "%s ", $5}'; echo
}
# PaperPlane's Mesa (EGL, GLESv2, GBM: headers, pkg-config files, libraries) at /, as RetroArch's build has it: one
# Mesa for every chip's root, built with glvnd, with glvnd's run-time libraries and build files (the
# recipe's deps), which give libGLESv2, its headers and glesv2.pc. The cores that draw with the GPU only.
mesa() { # name
  [ -f /deps/mesa-install.tar.gz ] || { echo "FAILED $1: needs PaperPlane's Mesa (deps mesa-install.tar.gz)"; exit 1; }
  tar -xzf /deps/mesa-install.tar.gz -C /
  for t in /deps/glvnd /deps/gl-build; do cp -a "$t/usr/." /usr/; done
  ldconfig
  [ -f /usr/include/GLES2/gl2.h ] || { echo "FAILED $1: no GLES2/gl2.h (deps glvnd, gl-build)"; exit 1; }
}
