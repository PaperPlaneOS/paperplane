# ppgrow, the first boot's GAMES helper (packages/ppgrow/ppgrow.c): a static aarch64 musl
# program. Runs in the musl SDK (tools/pkg.py). PPGROW_TEST=1 (tools/pkg.py run ppgrow --env PPGROW_TEST=1, for
# tests/behaviour/test_games_setup.py only, never cached or in an image) builds ppgrow-test with -DPPGROW_TEST, its
# power-cut stops. Fixed paths, stripped, no build id: a rebuild gives the same bytes.
set -eu
DEFS= NAME=ppgrow
if [ "${PPGROW_TEST:-0}" = 1 ]; then DEFS=-DPPGROW_TEST NAME=ppgrow-test; fi
cp /in/packages/ppgrow/ppgrow.c /tmp/ppgrow.c
cd /tmp
gcc -std=gnu11 -Os -mcpu=cortex-a35 -Wall -Wextra -Werror -static -no-pie -fno-pie $DEFS \
  -ffunction-sections -fdata-sections -Wl,--gc-sections -Wl,--build-id=none -s \
  -o /out/$NAME ppgrow.c
apk info -v 2>/dev/null | grep -E "^(gcc|musl|musl-dev|binutils)-[0-9]" | sort >/out/toolchain.txt
gcc --version | head -1 >>/out/toolchain.txt
