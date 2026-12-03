# ppxferd, the file transfer server (tools/xfer/): a static aarch64 musl program, its page (page.html,
# page.css, page.js) embedded by tools/xfer/embed.sh. Runs in the musl SDK (tools/pkg.py). Fixed paths, stripped, no
# build id: a rebuild gives the same bytes.
set -eu
mkdir /tmp/x
cd /in/tools/xfer
cp ppxferd.c fileops.c fileops.h page.html page.css page.js embed.sh /tmp/x/
cd /tmp/x
sh embed.sh page_files.h page.html page.css page.js
gcc -std=gnu11 -Os -mcpu=cortex-a35 -Wall -Wextra -Werror -static -no-pie -fno-pie \
  -ffunction-sections -fdata-sections -Wl,--gc-sections -Wl,--build-id=none -s \
  -o /out/ppxferd ppxferd.c fileops.c
apk info -v 2>/dev/null | grep -E "^(gcc|musl|musl-dev|binutils)-[0-9]" | sort >/out/toolchain.txt
gcc --version | head -1 >>/out/toolchain.txt
