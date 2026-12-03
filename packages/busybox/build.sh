# busybox-boot, the H700's small start-up BusyBox: BusyBox 1.37.0 from Debian's source package busybox
# 1:1.37.0-6 (the full BusyBox's own source version), every patch of debian/patches/series applied with no fuzz,
# configured with Debian's static config (debian/config/pkg/static) and only the applets the start-up scripts run
# (KEEP below) switched on: every other applet off, every other option as Debian's. Make runs as debian/rules does for
# that flavour (out of tree, silentoldconfig, CFLAGS from dpkg-buildflags with hardening=+all and -O2 dropped, so
# BusyBox's own -Os applies), and BusyBox's own strip. Runs in the glibc SDK, set busybox (tools/pkg.py: /dl the two
# source tarballs, /in/packages/busybox/boot.config, /out). VARIANT, a static aarch64 executable either way:
#   musl  = the same make line with CC=musl-gcc (Debian's musl-tools) and the kernel headers of Debian's
#           linux-libc-dev on the include path (the image's, packages/busybox/package.json);
#   glibc = Debian's toolchain as Debian builds busybox-static (tools/build_busybox_h700.sh builds it to compare).
# MODE=config only derives the config (/out/boot.config, to review); a build stops unless the derived config equals
# packages/busybox/boot.config byte for byte. config-vs-debian.diff in the output shows every line that differs from
# Debian's, and the build checks that each one is an applet switched off or an option of one. Build path /build,
# SOURCE_DATE_EPOCH, KCONFIG_NOTIMESTAMP, TZ and locale are fixed by the recipe.

# The applets kept, as config symbols (the //applet: lines' IF_ names). sh and ash are the
# shell (ash's tryexec runs a script with no #! line as the "ash" applet, so ash stays);
# mount, mkdir, stty, mkfifo, sleep, rm, setsid run before the first frame (traced); insmod is
# boot.sh's load_modules, which runs before the frontend when /etc/paperplane-modules lists any
# module (the builder writes it empty).
# BUSYBOX is the multiplexer itself (busybox_main, --list, --install; and the "busybox" entry
# ash's tab completion lists), as Debian's.
KEEP="BUSYBOX SH_IS_ASH ASH MOUNT MKDIR STTY MKFIFO SLEEP RM SETSID INSMOD"
EXPECT_APPLETS="ash busybox insmod mkdir mkfifo mount rm setsid sh sleep stty"
# Options outside the applets' own files that kconfig changed, each read and judged to change
# nothing the kept applets or ash use:
# Module tools' paths and options (depmod, modprobe, lsmod, modinfo only; insmod reads none);
# vi/awk; df/du/ls; cp/mv (copy_file.c); ps/top (procps.c); udhcp, ifupdown, TLS (networking);
# FEATURE_SYSLOG(_INFO): syslog output happens only when an applet sets LOGMODE_SYSLOG, which
# none of these does (mount only in its NFS daemonize, off in Debian's config too).
SHARED_OK="DEFAULT_DEPMOD_FILE DEFAULT_MODULES_DIR FEATURE_CHECK_TAINTED_MODULE FEATURE_MODUTILS_ALIAS
 FEATURE_MODUTILS_SYMBOLS FEATURE_ALLOW_EXEC FEATURE_HUMAN_READABLE FEATURE_PRESERVE_HARDLINKS
 FEATURE_SHOW_THREADS FEATURE_SYSLOG FEATURE_SYSLOG_INFO DHCPD_LEASES_FILE FEATURE_UDHCPC_ARPING
 FEATURE_UDHCPC_SANITIZEOPT FEATURE_UDHCPD_BASE_IP_ON_MAC FEATURE_UDHCPD_BOOTP FEATURE_UDHCP_8021Q
 FEATURE_UDHCP_RFC3397 IFUPDOWN_UDHCPC_CMD_OPTIONS TLS UDHCPC6_DEFAULT_SCRIPT UDHCPC_DEFAULT_INTERFACE
 UDHCPC_DEFAULT_SCRIPT UDHCPC_SLACK_FOR_BUGGY_SERVERS"
EXTRA_VERSION="PaperPlane busybox-boot, Debian 1:1.37.0-6 source"
ORIG_FILE=busybox_1.37.0.orig.tar.bz2
DEBIAN_FILE=busybox_1.37.0-6.debian.tar.xz
SRC_TREE=busybox-1.37.0
VARIANT="${VARIANT:?musl or glibc}"
MODE="${MODE:-build}"
JOBS="${JOBS:-4}"

set -euo pipefail
start=$(date +%s)
mkdir -p /build
cd /build
tar -xjf "/dl/$ORIG_FILE"
SRC=/build/$SRC_TREE
tar -xJf "/dl/$DEBIAN_FILE" -C "$SRC"
cd "$SRC"

# Debian's patch series, in order, as dpkg-source applies it: no fuzz, nothing left behind.
: > /out/debian-patches.txt
while read -r p _; do
  case "$p" in ''|'#'*) continue ;; esac
  echo "== applying debian/patches/$p"
  patch -p1 --fuzz=0 --no-backup-if-mismatch < "debian/patches/$p"
  echo "$p $(sha256sum "debian/patches/$p" | cut -d' ' -f1)" >> /out/debian-patches.txt
done < debian/patches/series
if find . -name '*.rej' -o -name '*.orig' | grep -q .; then
  echo "leftover .rej or .orig files" >&2; exit 1
fi

# debian/rules' config step for a flavour, in its own build folder:
oldconfig() {  # oldconfig <build dir>
  ( set +o pipefail; yes "" | make -C "$1" -f "$SRC/Makefile" KBUILD_SRC="$SRC" silentoldconfig V=1 >/dev/null )
}
# 1. Debian's own check, on Debian's static config: it comes back unchanged.
D=/build/b/debian-static
mkdir -p "$D"
cat debian/config/os/linux debian/config/pkg/static > "$D/.config"
oldconfig "$D"
diff -u debian/config/pkg/static "$D/.config"
echo "== Debian's static config: silentoldconfig gives it back unchanged"

# 2. Every symbol that gates an applet (the first IF_ name of each //applet: line).
grep -rhoE '^//applet:IF_[A-Z0-9_]+\(' --include='*.c' . | sed 's#^//applet:IF_##; s#($##' \
  | LC_ALL=C sort -u > /build/gates
for k in $KEEP; do
  grep -qx "$k" /build/gates || { echo "kept symbol $k gates no applet" >&2; exit 1; }
done
echo "== $(wc -l < /build/gates) applet symbols, keeping $KEEP"

# 3. Debian's static config with every other applet symbol off; silentoldconfig drops the
# options that only those applets had.
B=/build/b/$VARIANT
mkdir -p "$B"
cp "$D/.config" "$B/.config"
while read -r g; do
  case " $KEEP " in *" $g "*) continue ;; esac
  sed -i "s/^CONFIG_$g=y\$/# CONFIG_$g is not set/" "$B/.config"
done < /build/gates
oldconfig "$B"
cp "$B/.config" /out/.config
diff -u "$D/.config" "$B/.config" > /out/config-vs-debian.diff || true

# Every value that differs from Debian's (kconfig changed only what the applets switched off
# forced). Each must be an applet symbol switched off, or an option defined in a source file
# whose applets are all off; anything else is a shared option and must be in SHARED_OK.
symvals() {
  sed -n 's/^CONFIG_\([A-Z0-9_]*\)=\(.*\)/\1 \2/p; s/^# CONFIG_\([A-Z0-9_]*\) is not set/\1 n/p' "$1" | LC_ALL=C sort
}
SHARED_OK="$(echo $SHARED_OK)"
symvals "$D/.config" > /build/vals-debian
symvals "$B/.config" > /build/vals-boot
LC_ALL=C join -a1 -a2 -e absent -o 0,1.2,2.2 /build/vals-debian /build/vals-boot \
  | awk '$2 != $3' > /out/config-changes.txt
: > /out/config-changes-explained.txt
bad=0
while read -r s from to; do
  if grep -qx "$s" /build/gates; then
    case " $KEEP " in *" $s "*) echo "kept applet changed: $s $from $to" >&2; bad=1 ;; esac
    [ "$to" = n ] || { echo "applet symbol not switched off: $s $from $to" >&2; bad=1; }
    echo "$s $from $to applet-off" >> /out/config-changes-explained.txt
    continue
  fi
  f="$(grep -rlE "^(//config:)?config $s\$" --include='*.c' --include='Config.*' . | head -1 || true)"
  g="$(grep -ohE '^//applet:IF_[A-Z0-9_]+\(' "$f" 2>/dev/null | sed 's#^//applet:IF_##; s#($##' | LC_ALL=C sort -u | tr '\n' ' ' || true)"
  kept=""
  for k in $g; do case " $KEEP " in *" $k "*) kept="$kept $k" ;; esac; done
  if [ -n "$g" ] && [ -z "$kept" ]; then
    echo "$s $from $to option-of-off-applets ${f#./} ($g)" >> /out/config-changes-explained.txt
  else
    case " $SHARED_OK " in
      *" $s "*) echo "$s $from $to shared-reviewed ${f#./}" >> /out/config-changes-explained.txt ;;
      *) echo "shared option changed: $s $from -> $to (${f#./}; applets: ${g:-none}${kept:+; kept:$kept})" >&2; bad=1 ;;
    esac
  fi
done < /out/config-changes.txt
[ "$bad" = 0 ] || { echo "config differs from Debian's in more than applets and their options" >&2; exit 1; }
echo "== config: only applets off, and their options gone"

if [ "$MODE" = config ]; then
  cp "$B/.config" /out/boot.config
  echo "== config written"
  exit 0
fi
cmp "$B/.config" /in/packages/busybox/boot.config \
  || { echo "the derived config is not packages/busybox/boot.config" >&2; exit 1; }
echo "== config equals packages/busybox/boot.config"

# Debian's flags (debian/rules: hardening=+all, -O2 filtered out), from this folder as there.
eval "$(DEB_BUILD_MAINT_OPTIONS=hardening=+all dpkg-buildflags --export=sh)"
CFLAGS="$(printf ' %s ' "$CFLAGS" | sed 's/ -O2 / /g; s/^ *//; s/ *$//')"
MAKEVARS=()
if [ "$VARIANT" = musl ]; then
  # musl-gcc's specs leave /usr/include out; BusyBox needs the kernel's UAPI headers only.
  mkdir -p /build/kh
  cp -a /usr/include/linux /usr/include/asm-generic /build/kh/
  cp -a /usr/include/aarch64-linux-gnu/asm /build/kh/asm
  CFLAGS="$CFLAGS -isystem /build/kh"
  MAKEVARS+=(CC=musl-gcc)
fi
echo "CFLAGS=$CFLAGS"
echo "CPPFLAGS=$CPPFLAGS"
echo "LDFLAGS=$LDFLAGS"
make -C "$B" -f "$SRC/Makefile" KBUILD_SRC="$SRC" -j"$JOBS" all V=1 ${MAKEVARS[@]+"${MAKEVARS[@]}"} \
  BB_EXTRA_VERSION="$EXTRA_VERSION" \
  CONFIG_EXTRA_CFLAGS="$CFLAGS $CPPFLAGS" \
  CONFIG_EXTRA_LDFLAGS="$CFLAGS $LDFLAGS"

cp "$B/busybox" /out/busybox-boot
cp "$B/busybox_unstripped" "$B/busybox_unstripped.map" /out/
/out/busybox-boot --list | LC_ALL=C sort > /out/applets.txt
want="$(printf '%s\n' $EXPECT_APPLETS | LC_ALL=C sort)"
[ "$(cat /out/applets.txt)" = "$want" ] || { echo "applets are not: $EXPECT_APPLETS" >&2; cat /out/applets.txt; exit 1; }
if readelf -lW /out/busybox-boot | grep -q INTERP || readelf -dW /out/busybox-boot | grep -q NEEDED; then
  echo "not a static executable" >&2; exit 1
fi
readelf -hW /out/busybox-boot | grep -q 'AArch64' || { echo "not aarch64" >&2; exit 1; }

{
  echo "variant $VARIANT"
  echo "gcc $(gcc --version | head -1)"
  if [ "$VARIANT" = musl ]; then echo "libc musl $(dpkg-query -W -f '${Version}' musl-dev)"; \
  else echo "libc glibc $(dpkg-query -W -f '${Version}' libc6-dev)"; fi
  echo "linux_headers $(dpkg-query -W -f '${Version}' linux-libc-dev)"
  echo "binutils $(dpkg-query -W -f '${Version}' binutils)"
  echo "bytes $(stat -c %s /out/busybox-boot)"
  echo "file $(file -b /out/busybox-boot)"
  echo "banner $(/out/busybox-boot 2>&1 | head -1)"
  echo "applets $(tr '\n' ' ' < /out/applets.txt)"
  echo "cflags $CFLAGS $CPPFLAGS"
  echo "ldflags $CFLAGS $LDFLAGS"
  echo "elapsed_seconds $(( $(date +%s) - start ))"
} > /out/info.txt
cat /out/info.txt
