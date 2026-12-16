# BlueALSA 5.0.0 (packages/bluez-alsa/package.json) for the H700 images: bluealsad with the A2DP source profile and
# SBC (libsbc), bluealsactl and the ALSA plugins, linked against Debian trixie's libraries of the glibc SDK's set
# btaudio (the same versions the image stages, packages/debian-sets/btaudio-libs.json). Runs in that SDK (tools/pkg.py:
# /dl the release archive, /out the outputs). Fixed paths, no build id, stripped: a rebuild gives the same bytes.
# Paths compiled in: the D-Bus service org.bluealsa, the ALSA plugin folder /usr/lib/aarch64-linux-gnu/alsa-lib and
# the storage folder /run/ppbt-audio/lib/bluealsa (tmpfs; a device's volume is kept for one boot).
set -euo pipefail
mkdir -p /tmp/b
cd /tmp/b
tar -xzf /dl/bluez-alsa-5.0.0.tar.gz
cd bluez-alsa-5.0.0
autoreconf --install --force >/tmp/b/autoreconf.log 2>&1 || { cat /tmp/b/autoreconf.log; exit 1; }
./configure --prefix=/usr --sysconfdir=/etc --localstatedir=/run/ppbt-audio \
  --with-alsaplugindir=/usr/lib/aarch64-linux-gnu/alsa-lib --with-alsaconfdir=/etc/alsa/conf.d \
  --with-dbusconfdir=/etc/dbus-1/system.d --disable-static --disable-aplay --disable-manpages --disable-test \
  CFLAGS="-O2 -mcpu=cortex-a53 -ffile-prefix-map=/tmp/b=. -D_FORTIFY_SOURCE=2 -fstack-protector-strong" \
  LDFLAGS="-Wl,--build-id=none -Wl,-z,relro,-z,now -Wl,--as-needed" >/tmp/b/configure.log 2>&1 \
  || { tail -40 /tmp/b/configure.log; exit 1; }
make -j"${JOBS:-8}" >/tmp/b/make.log 2>&1 || { tail -60 /tmp/b/make.log; exit 1; }
make install DESTDIR=/tmp/b/inst >/tmp/b/install.log 2>&1 || { tail -40 /tmp/b/install.log; exit 1; }
P=/tmp/b/inst/usr/lib/aarch64-linux-gnu/alsa-lib
install -m 0755 /tmp/b/inst/usr/bin/bluealsad /tmp/b/inst/usr/bin/bluealsactl /out/
install -m 0644 "$P/libasound_module_pcm_bluealsa.so" "$P/libasound_module_ctl_bluealsa.so" LICENSE /out/
strip --strip-unneeded /out/bluealsad /out/bluealsactl /out/libasound_module_pcm_bluealsa.so \
  /out/libasound_module_ctl_bluealsa.so
{
  dpkg-query -W -f '${Package} ${Version}\n' gcc-14 libc6-dev binutils autoconf automake libtool libasound2-dev \
    libbluetooth-dev libdbus-1-dev libglib2.0-dev libsbc-dev
  sed -n 's/^#define PACKAGE_VERSION /version /p' config.h
} >/out/toolchain.txt
