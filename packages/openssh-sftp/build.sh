# OpenSSH's sftp-server for the card, the only program built from the tarball: without OpenSSL or zlib,
# static aarch64 musl. Runs in the musl SDK with make (tools/pkg.py: /dl the source). Stripped, no build id: a rebuild
# gives the same bytes.
set -eu
FLAGS="-Os -mcpu=cortex-a35 -ffunction-sections -fdata-sections"
LINK="-static -no-pie -Wl,--gc-sections -Wl,--build-id=none"
mkdir /tmp/b
cd /tmp/b
tar -xzf /dl/openssh_*.orig.tar.gz
cd openssh-*
CFLAGS="$FLAGS -fno-pie" LDFLAGS="$LINK" ./configure --without-openssl --without-zlib \
  --without-pie --without-hardening --disable-lastlog --disable-utmp --disable-utmpx --disable-wtmp \
  --disable-wtmpx >/out/openssh-configure.log 2>&1
make -j4 sftp-server >/out/openssh-make.log 2>&1
strip -o /out/sftp-server sftp-server
apk info -v 2>/dev/null | grep -E "^(gcc|musl|musl-dev|binutils|make)-[0-9]" | sort >/out/toolchain.txt
gcc --version | head -1 >>/out/toolchain.txt
