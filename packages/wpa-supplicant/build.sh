# wpa_supplicant and wpa_cli for the card: static aarch64 musl programs, wpa_supplicant with libnl's
# libnl-3 and libnl-genl-3 linked in (libnl-route-3, the third library, is not built: wpa_supplicant uses it only with
# CONFIG_LIBNL3_ROUTE, which wpa_supplicant.config leaves off; it would need flex and bison). Runs in the musl SDK, set
# wifi (tools/pkg.py: /dl the two tarballs, /in the configuration). The flags are the other card tools': -Os for a
# Cortex-A35 (the H700's A53 runs it: both ARMv8.0-A), sections collected, static, no PIE, no build id; stripped. Fixed
# paths: a rebuild gives the same bytes.
set -eu
FLAGS="-Os -mcpu=cortex-a35 -ffunction-sections -fdata-sections -fno-pie"
mkdir /tmp/b
cd /tmp/b
tar -xzf /dl/libnl-3.12.0.tar.gz --no-same-owner
tar -xzf /dl/wpa_supplicant-2.12.tar.gz --no-same-owner

# libnl: its static libraries libnl-3 and libnl-genl-3 only; the headers stay in its tree (include/, with the
# version.h configure writes). configure stops without flex and bison, which only libnl-route-3's grammars need:
# FLEX and YACC name `false`, so a target that ran either would fail, not pass unnoticed.
cd /tmp/b/libnl-3.12.0
FLEX=false YACC=false ./configure --disable-shared --enable-static --disable-cli --disable-debug CFLAGS="$FLAGS" \
  >/out/libnl-configure.log 2>&1
make -j"${JOBS:-4}" lib/libnl-3.la lib/libnl-genl-3.la >/out/libnl-make.log 2>&1
mkdir -p /tmp/b/lib
cp lib/.libs/libnl-3.a lib/.libs/libnl-genl-3.a /tmp/b/lib/

# wpa_supplicant and wpa_cli, with packages/wpa-supplicant/wpa_supplicant.config.
cd /tmp/b/wpa_supplicant-2.12/wpa_supplicant
cp /in/packages/wpa-supplicant/wpa_supplicant.config .config
make -j"${JOBS:-4}" V=1 wpa_supplicant wpa_cli >/out/wpa-make.log 2>&1
strip --strip-all -o /out/wpa_supplicant wpa_supplicant
strip --strip-all -o /out/wpa_cli wpa_cli
/out/wpa_supplicant -v | head -1 >/out/version.txt
{
  apk info -v 2>/dev/null | grep -E "^(gcc|musl|musl-dev|binutils|make|linux-headers|pkgconf)-[0-9]" | sort
  gcc --version | head -1
  /out/wpa_supplicant -h 2>&1 | sed -n '/drivers:/,/options:/p'
} >/out/toolchain.txt
