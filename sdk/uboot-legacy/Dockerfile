# The uboot-legacy SDK (sdk/uboot-legacy/sdk.json): Debian bullseye, amd64, packages from the snapshot
# 20260824T000000Z, installed offline, and the Linaro GCC 6.3.1 toolchain, for the RK3326 vendor U-Boot only. On an
# arm64 host it runs under emulation. tools/sdk.py gives each stage its files from the download cache as named build
# contexts (<x>-debs and <x>-pins as in sdk/glibc/Dockerfile; toolchain: the toolchain's archive) and builds with
# --network none; every file is checked here again.
#   stage sdk: the base image, base.json (gcc, libc6-dev) and the toolchain at /opt/gcc-linaro-6.3.1;
#   stage set: sets/u-boot.json, the host tools of U-Boot's build.
FROM mirror.gcr.io/library/debian@sha256:e5b6442dd2e9684cf5e87d8338b5968f3b348636fc0be6d7850a381e3731a2bd AS sdk
RUN --mount=type=bind,from=sdk-debs,target=/debs --mount=type=bind,from=sdk-pins,target=/pins \
    --mount=type=bind,from=toolchain,target=/toolchain set -eu; \
    cd /debs; \
    sha256sum --check --strict --quiet /pins/debs.sha256; \
    test "$(ls | wc -l)" = "$(wc -l < /pins/debs.sha256)"; \
    echo "deb [check-valid-until=no] http://snapshot.debian.org/archive/debian/20260824T000000Z bullseye main" > /etc/apt/sources.list; \
    echo "deb [check-valid-until=no] http://snapshot.debian.org/archive/debian-security/20260824T000000Z bullseye-security main" >> /etc/apt/sources.list; \
    echo "deb [check-valid-until=no] http://snapshot.debian.org/archive/debian/20260824T000000Z bullseye-updates main" >> /etc/apt/sources.list; \
    apt-get install -y --no-install-recommends -qq -o APT::Sandbox::User=root $(sed 's|^[0-9a-f]*  |/debs/|' /pins/debs.sha256); \
    cd /toolchain; \
    sha256sum --check --strict --quiet toolchain.sha256; \
    mkdir -p /opt/gcc-linaro-6.3.1; \
    tar -xzf "$(sed 's|^[0-9a-f]*  ||' toolchain.sha256)" -C /opt/gcc-linaro-6.3.1 --strip-components=1 --no-same-owner; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/*.bin

FROM sdk AS set
RUN --mount=type=bind,from=set-debs,target=/debs --mount=type=bind,from=set-pins,target=/pins set -eu; \
    cd /debs; \
    sha256sum --check --strict --quiet /pins/debs.sha256; \
    test "$(ls | wc -l)" = "$(wc -l < /pins/debs.sha256)"; \
    apt-get install -y --no-install-recommends -qq -o APT::Sandbox::User=root $(sed 's|^[0-9a-f]*  |/debs/|' /pins/debs.sha256); \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/*.bin
