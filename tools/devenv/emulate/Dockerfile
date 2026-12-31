# SPDX-License-Identifier: GPL-3.0-or-later
# The compiler for the emulator's kernel (build_kernel.sh here): Debian's GCC for arm64, run as this computer's own
# program. The devices' kernels are built in the arm64 SDK image instead, whose bytes are pinned; under emulation on an
# x86-64 computer that takes an hour, and nothing here goes on a device. Same base image and package date as the SDK's.
FROM debian@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2
RUN set -eux; \
    rm -f /etc/apt/sources.list.d/*; \
    { echo "deb [check-valid-until=no] http://snapshot.debian.org/archive/debian/20261101T000000Z trixie main"; \
      echo "deb [check-valid-until=no] http://snapshot.debian.org/archive/debian-security/20261101T000000Z trixie-security main"; \
    } > /etc/apt/sources.list; \
    printf 'Acquire::Retries "5";\n' > /etc/apt/apt.conf.d/80-retries; \
    apt-get update -qq; \
    apt-get install -y -qq --no-install-recommends gcc libc6-dev gcc-aarch64-linux-gnu libc6-dev-arm64-cross \
      make patch bc bison flex perl python3 xz-utils libssl-dev libelf-dev; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/*.bin
