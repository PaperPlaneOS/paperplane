# ppxrbt, the XR829's Bluetooth start (packages/ppxrbt/ppxrbt.c): a static aarch64 musl program. Runs in
# the musl SDK (tools/pkg.py: /in the inputs, /out the output). Fixed paths, stripped, no build id: a rebuild gives
# the same bytes.
set -eu
cp /in/packages/ppxrbt/ppxrbt.c /tmp/ppxrbt.c
cd /tmp
gcc -std=gnu11 -Os -mcpu=cortex-a53 -Wall -Wextra -Werror -static -no-pie -fno-pie \
  -ffunction-sections -fdata-sections -Wl,--gc-sections -Wl,--build-id=none -s \
  -o /out/ppxrbt ppxrbt.c
apk info -v 2>/dev/null | grep -E "^(gcc|musl|musl-dev|binutils)-[0-9]" | sort >/out/toolchain.txt
gcc --version | head -1 >>/out/toolchain.txt
