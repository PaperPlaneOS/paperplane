# ppbt-audio (packages/ppbt-audio/ppbt-audio.c), the H700 images' Bluetooth audio relay, linked against Debian
# trixie's libasound.so.2 and libdbus-1.so.3 (the glibc SDK's set btaudio: the versions the image ships). Runs in that
# SDK (tools/pkg.py: /in the inputs, /out the output). Fixed paths, stripped, no build id: a rebuild gives the same
# bytes.
set -euo pipefail
mkdir -p /tmp/b
cp /in/packages/ppbt-audio/ppbt-audio.c /tmp/b/
cd /tmp/b
gcc -std=gnu11 -O2 -mcpu=cortex-a53 -Wall -Wextra -Werror -fPIE -pie -D_FORTIFY_SOURCE=2 -fstack-protector-strong \
  -ffile-prefix-map=/tmp/b=. $(pkg-config --cflags alsa dbus-1) -o ppbt-audio ppbt-audio.c \
  -Wl,--build-id=none -Wl,-z,relro,-z,now -Wl,--as-needed $(pkg-config --libs alsa dbus-1) -s
cp ppbt-audio /out/
dpkg-query -W -f '${Package} ${Version}\n' gcc-14 libc6-dev binutils libasound2-dev libdbus-1-dev >/out/toolchain.txt
