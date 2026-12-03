# The glibc SDK (sdk/glibc/sdk.json): Debian trixie, arm64, packages from the snapshot 20261101T000000Z, installed
# offline. tools/sdk.py gives each stage its .deb files from the download cache as named build contexts (<x>-debs: the
# files, <x>-pins: their SHA-256 list) and builds with --network none; every file is checked here again, then apt
# installs exactly those files.
#   stage sdk: the base image and base.json (gcc, libc6-dev), what every glibc build has in common;
#   stage set: one build's packages on it (sets/<name>.json), so each build sees its own packages and no
#   others.
# The snapshot's sources.list is written for the record; there are no package lists, so apt cannot fetch anything.
FROM debian@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2 AS sdk
RUN --mount=type=bind,from=sdk-debs,target=/debs --mount=type=bind,from=sdk-pins,target=/pins set -eux; \
    cd /debs; \
    sha256sum --check --strict --quiet /pins/debs.sha256; \
    test "$(ls | wc -l)" = "$(wc -l < /pins/debs.sha256)"; \
    rm -f /etc/apt/sources.list.d/debian.sources; \
    echo "deb [check-valid-until=no] http://snapshot.debian.org/archive/debian/20261101T000000Z trixie main" > /etc/apt/sources.list; \
    echo "deb [check-valid-until=no] http://snapshot.debian.org/archive/debian-security/20261101T000000Z trixie-security main" >> /etc/apt/sources.list; \
    apt-get install -y --no-install-recommends -qq $(sed 's|^[0-9a-f]*  |/debs/|' /pins/debs.sha256); \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/*.bin

FROM sdk AS set
RUN --mount=type=bind,from=set-debs,target=/debs --mount=type=bind,from=set-pins,target=/pins set -eux; \
    cd /debs; \
    sha256sum --check --strict --quiet /pins/debs.sha256; \
    test "$(ls | wc -l)" = "$(wc -l < /pins/debs.sha256)"; \
    apt-get install -y --no-install-recommends -qq $(sed 's|^[0-9a-f]*  |/debs/|' /pins/debs.sha256); \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/*.bin
