# The musl SDK (sdk/musl/sdk.json): Alpine 3.20, arm64, packages installed offline. tools/sdk.py gives each stage its
# .apk files from the download cache as named build contexts (<x>-apks: the files, <x>-pins: their SHA-256 list) and
# builds with --network none; every file is checked here again, then apk installs exactly those files (apk checks
# each one's signature against the base image's Alpine keys).
#   stage sdk: the base image and base.json (gcc, musl-dev, binutils), what every musl build has in common;
#   stage set: one build's packages on it (sets/<name>.json), so each build sees its own packages and no
#   others.
FROM alpine@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc AS sdk
RUN --mount=type=bind,from=sdk-apks,target=/apks --mount=type=bind,from=sdk-pins,target=/pins set -eux; \
    cd /apks; \
    sha256sum -c -s /pins/apks.sha256; \
    test "$(ls | wc -l)" = "$(wc -l < /pins/apks.sha256)"; \
    apk add --no-network --no-cache -q $(sed 's|^[0-9a-f]*  |/apks/|' /pins/apks.sha256)

FROM sdk AS set
RUN --mount=type=bind,from=set-apks,target=/apks --mount=type=bind,from=set-pins,target=/pins set -eux; \
    cd /apks; \
    sha256sum -c -s /pins/apks.sha256; \
    test "$(ls | wc -l)" = "$(wc -l < /pins/apks.sha256)"; \
    apk add --no-network --no-cache -q $(sed 's|^[0-9a-f]*  |/apks/|' /pins/apks.sha256)
