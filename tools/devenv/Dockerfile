# The host tools of tools/dev: everything PaperPlane's build, tests, emulator and push need on the computer, at one
# version, so nothing but Docker is installed there. The device's programs are not built here: they are built in the
# arm64 SDK images (sdk/), which this container starts through the host's Docker.
#
# The base image is sdk/glibc's (its index: amd64 and arm64), the packages are Debian's at the SDK's snapshot date.
# Built from source: mke2fs (the root file system's bytes depend on it) and FreeType (the menu's glyph files do) at the
# versions the two repositories pin; mtools at the version the releases are made with (the BOOT partition names it);
# Python 3.14, as tools/make_update.py uses its zstd module.
#
# mtools gives other bytes on Linux than on a Mac, where the releases are made. The Mac's writes a long-name entry for the
# volume label and for each name with an extension; Linux's writes none for the label, which image/common.py refuses,
# and keeps an 8.3 name's lower case in two bits of its short entry. The two added lines give the Mac's bytes, so an
# image's BOOT partition is the same from both.
#
# mke2fs notes in the file system whether the computer's char is signed. It is on x86-64 and on a Mac, but not on arm64
# Linux, so -fsigned-char makes it so there.
FROM debian@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2 AS base
RUN set -eux; \
    rm -f /etc/apt/sources.list.d/*; \
    { echo "deb [check-valid-until=no] http://snapshot.debian.org/archive/debian/20261101T000000Z trixie main"; \
      echo "deb [check-valid-until=no] http://snapshot.debian.org/archive/debian-security/20261101T000000Z trixie-security main"; \
    } > /etc/apt/sources.list; \
    printf 'Acquire::Retries "5";\n' > /etc/apt/apt.conf.d/80-retries; \
    apt-get update -qq; \
    apt-get install -y -qq --no-install-recommends ca-certificates curl gcc libc6-dev make pkgconf xz-utils

FROM tonistiigi/binfmt@sha256:400a4873b838d1b89194d982c45e5fb3cda4593fbfd7e08a02e76b03b21166f0 AS binfmt

FROM base AS built
# Each file from the first address that gives it with its pinned hash.
RUN set -eu; mkdir /src; cd /src; \
    get() { sha=$1 file=${2##*/}; shift; for url; do \
        if curl -fsSL --retry 2 --connect-timeout 20 --speed-limit 1000 --speed-time 30 -o "$file" "$url" \
          && echo "$sha  $file" | sha256sum -c -; then return 0; fi; done; echo "$file: no address gave it" >&2; exit 1; }; \
    get fd5bf388cbdbe006a3d3b318d983b2948382440acc85a87f1e7d108653e8db0b \
      https://cdn.kernel.org/pub/linux/kernel/people/tytso/e2fsprogs/v1.47.4/e2fsprogs-1.47.4.tar.xz \
      https://www.kernel.org/pub/linux/kernel/people/tytso/e2fsprogs/v1.47.4/e2fsprogs-1.47.4.tar.xz; \
    get 36bc4f1cc413335368ee656c42afca65c5a3987e8768cc28cf11ba775e785a5f \
      https://download.savannah.gnu.org/releases/freetype/freetype-2.14.3.tar.xz \
      https://downloads.sourceforge.net/project/freetype/freetype2/2.14.3/freetype-2.14.3.tar.xz; \
    get 10cd1111da87bf2400a380c1639a6cba8bfb937a24f9c51f5f88d393ae5f6f76 \
      https://ftpmirror.gnu.org/gnu/mtools/mtools-4.0.49.tar.gz \
      https://ftp.gnu.org/gnu/mtools/mtools-4.0.49.tar.gz; \
    get 700b6544c39dab58dcde2d9358e77a3408995aa1bf9fa6eb51105432fe4e6335 \
      https://www.python.org/ftp/python/3.14.11/Python-3.14.11.tar.xz
RUN set -eux; apt-get install -y -qq --no-install-recommends \
      libssl-dev zlib1g-dev libbz2-dev liblzma-dev libzstd-dev libffi-dev libsqlite3-dev libreadline-dev >/dev/null; \
    cd /src; tar -xJf Python-3.14.11.tar.xz; cd Python-3.14.11; \
    ./configure -q --prefix=/opt/python --without-ensurepip --disable-test-modules >/dev/null; \
    make -s -j"$(nproc)" >/dev/null 2>&1; make -s install >/dev/null 2>&1; \
    /opt/python/bin/python3 -I -c 'import bz2, ctypes, hashlib, lzma, sqlite3, ssl, zlib; from compression import zstd'
RUN set -eux; cd /src; tar -xzf mtools-4.0.49.tar.gz; cd mtools-4.0.49; \
    sed -i 's/^\tif(!\*mangled) {$/\tif(ext) *mangled |= 1;\n&/' file_name.c; \
    sed -i 's/^\twchar_to_dos(cp, wbuffer, ans->base, len, mangled);$/&\n\t*mangled |= 1;/' mlabel.c; \
    [ "$(cat file_name.c mlabel.c | grep -cE '^.(if\(ext\) )?\*mangled \|= 1;$')" = 2 ]; \
    ./configure -q --prefix=/opt/mtools --without-x --disable-floppyd >/dev/null; make -s >/dev/null; make -s install >/dev/null
RUN set -eux; cd /src; for f in e2fsprogs-*.tar.xz freetype-*.tar.xz; do tar -xJf "$f"; done; \
    cd /src/e2fsprogs-1.47.4; CFLAGS='-O2 -fsigned-char' ./configure -q --prefix=/opt/e2fsprogs --disable-nls --disable-fuse2fs >/dev/null; \
    make -s -j"$(nproc)" >/dev/null; make -s install >/dev/null; \
    cd /src/freetype-2.14.3; ./configure -q --prefix=/opt/homebrew/Cellar/freetype/2.14.3 --disable-shared --with-zlib=no \
      --with-bzip2=no --with-png=no --with-harfbuzz=no --with-brotli=no >/dev/null; \
    make -s -j"$(nproc)" >/dev/null; make -s install >/dev/null

# On an x86-64 computer the arm64 SDK containers are emulated, and most of a build's time is the compiler's. These are
# Debian's cross builds of the SDK's own compiler and assembler, from the same snapshot, with the libraries they need;
# cross/docker puts them into those containers. /opt/binfmt has the emulator itself, for guard.sh. On arm64 both folders
# stay empty. GCC 14 is sdk/glibc's; sdk/glibc-gcc13 also has GCC 13.
FROM base AS cross
COPY cross/launch.c /src/
COPY --from=binfmt /usr/bin/ /src/binfmt/
RUN set -eux; mkdir -p /opt/binfmt /opt/cross/lib; [ "$(dpkg --print-architecture)" = amd64 ] || exit 0; \
    cp /src/binfmt/qemu-aarch64 /opt/binfmt/; \
    apt-get install -y -qq --no-install-recommends gcc-13-aarch64-linux-gnu g++-13-aarch64-linux-gnu \
      gcc-14-aarch64-linux-gnu g++-14-aarch64-linux-gnu >/dev/null; \
    for v in 13 14; do mkdir -p /opt/cross/$v; \
      for t in cc1 cc1plus lto1; do cp /usr/libexec/gcc-cross/aarch64-linux-gnu/$v/$t /opt/cross/$v/; done; \
      cp -L /usr/bin/aarch64-linux-gnu-as /opt/cross/$v/as; \
      gcc -O2 -static -Wall -Wextra -Werror -DGCC_MAJOR="\"$v\"" -o /opt/cross/$v/launch /src/launch.c; done; \
    ldd /opt/cross/1?/cc1 /opt/cross/1?/cc1plus /opt/cross/1?/lto1 /opt/cross/1?/as | sed -n 's/.*=> \(\/[^ ]*\) .*/\1/p' | sort -u | xargs -I{} cp -L {} /opt/cross/lib/; \
    cp -L /lib64/ld-linux-x86-64.so.2 /opt/cross/lib/; \
    find /opt/cross -type f | LC_ALL=C sort | xargs sha256sum | sha256sum | cut -c1-12 > /src/id; mv /src/id /opt/cross/id

FROM base AS dev
RUN set -eux; \
    apt-get install -y -qq --no-install-recommends \
      docker-cli docker-buildx git python3 g++ libc6-dev perl openssl patch dash file bc diffutils \
      dosfstools lz4 xz-utils zstd libarchive-tools p7zip-full device-tree-compiler \
      ffmpeg libavformat-dev libavcodec-dev libavutil-dev libswscale-dev libswresample-dev librsvg2-bin fonts-dejavu-core \
      nodejs openssh-client sshpass rsync util-linux procps iproute2 \
      qemu-system-arm qemu-system-gui qemu-system-modules-opengl qemu-utils ipxe-qemu \
      libgl1-mesa-dri xdotool python3-tk \
      xvfb tigervnc-standalone-server tigervnc-tools tigervnc-viewer; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/*.bin
COPY --from=built /opt/e2fsprogs /opt/e2fsprogs
COPY --from=built /opt/mtools /opt/mtools
COPY --from=built /opt/python /opt/python
# The menu looks for FreeType (whose version build_cjk.py and build_fonts.py read there) and for FFmpeg (FF_HOST in its
# Makefile, for the tests) where Homebrew puts them. FreeType is a static library, so that a program built against it
# does not load Debian's at run time.
COPY --from=built /opt/homebrew/Cellar /opt/homebrew/Cellar
RUN mkdir -p /opt/homebrew/opt && ln -s ../Cellar/freetype/2.14.3 /opt/homebrew/opt/freetype \
    && mkdir /opt/homebrew/opt/ffmpeg && cd /opt/homebrew/opt/ffmpeg \
    && ln -s "/usr/include/$(gcc -dumpmachine)" include && ln -s "/usr/lib/$(gcc -dumpmachine)" lib \
    && git config --system --add safe.directory '*'
ENV PATH=/opt/python/bin:/opt/mtools/bin:/opt/e2fsprogs/sbin:/opt/e2fsprogs/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ENV LC_ALL=C.UTF-8 PP_DEV_CONTAINER=1
COPY --from=cross /opt/binfmt /opt/binfmt
COPY --from=cross /opt/cross /opt/cross
COPY cross/docker /usr/local/bin/docker
COPY entry.sh /usr/local/bin/pp-dev-entry
ENTRYPOINT ["pp-dev-entry"]
