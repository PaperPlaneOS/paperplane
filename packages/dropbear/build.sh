# Dropbear for the card, the SSH server: dropbear, dropbearkey and scp in one program (MULTI=1), static aarch64 musl,
# with packages/dropbear/localoptions.h and its bundled LibTomCrypt and LibTomMath; and dbclient-test, a client built
# with the same options for tests/behaviour/test_ssh.py only (never in an image). Runs in the musl SDK with make
# (tools/pkg.py: /dl the source). Stripped, no build id: a rebuild gives the same bytes.
set -eu
FLAGS="-Os -mcpu=cortex-a35 -ffunction-sections -fdata-sections"
LINK="-static -no-pie -Wl,--gc-sections -Wl,--build-id=none"
mkdir /tmp/b
cd /tmp/b
tar -xjf /dl/dropbear_*.orig.tar.bz2
cd dropbear-*
cp /in/packages/dropbear/localoptions.h localoptions.h
CFLAGS="$FLAGS -fno-pie" LDFLAGS="$LINK" ./configure --enable-static --enable-bundled-libtom \
  --disable-zlib --disable-lastlog --disable-utmp --disable-utmpx --disable-wtmp --disable-wtmpx \
  --disable-pututline --disable-pututxline >/out/dropbear-configure.log 2>&1
make -j4 PROGRAMS="dropbear dropbearkey scp" MULTI=1 STATIC=1 >/out/dropbear-make.log 2>&1
strip -o /out/dropbear dropbearmulti
# The client, for tests/behaviour/test_ssh.py only (never in an image): a fresh tree, the same options.
mkdir /tmp/c
cd /tmp/c
tar -xjf /dl/dropbear_*.orig.tar.bz2
cd dropbear-*
cp /in/packages/dropbear/localoptions.h localoptions.h
CFLAGS="$FLAGS -fno-pie" LDFLAGS="$LINK" ./configure --enable-static --enable-bundled-libtom \
  --disable-zlib >/dev/null 2>&1
make -j4 PROGRAMS="dbclient" STATIC=1 >/out/dbclient-make.log 2>&1
strip -o /out/dbclient-test dbclient
apk info -v 2>/dev/null | grep -E "^(gcc|musl|musl-dev|binutils|make)-[0-9]" | sort >/out/toolchain.txt
gcc --version | head -1 >>/out/toolchain.txt
