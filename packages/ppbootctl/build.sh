# ppbootctl, the boot control record's tool (packages/ppbootctl/ppbootctl.c, ppbc.h): a static aarch64 musl program.
# Runs in the musl SDK (tools/pkg.py). Fixed paths, stripped, no build id: a rebuild gives the same bytes.
set -eu
cp /in/packages/ppbootctl/ppbootctl.c /in/packages/ppbootctl/ppbc.h /tmp/
cd /tmp
gcc -std=gnu11 -Os -mcpu=cortex-a35 -Wall -Wextra -Werror -static -no-pie -fno-pie \
  -ffunction-sections -fdata-sections -Wl,--gc-sections -Wl,--build-id=none -s \
  -o /out/ppbootctl ppbootctl.c
apk info -v 2>/dev/null | grep -E "^(gcc|musl|musl-dev|binutils)-[0-9]" | sort >/out/toolchain.txt
gcc --version | head -1 >>/out/toolchain.txt
