# litmus, the WebDAV server test suite (GPL-2.0), for tests/behaviour/test_xfer.py class Litmus only: it
# runs in its own container against ppxferd and is never in an image. Debian bookworm's package.
#   docker build --platform linux/arm64 -t a10cfw-litmus:1 -f tests/behaviour/xfer/litmus.Dockerfile tests/behaviour/xfer
FROM debian:bookworm-slim@sha256:abd67ffcfa541b485a3dff59865ab629aa048a6c613e639d36e7456b0b229241
RUN apt-get update && apt-get install -y --no-install-recommends litmus && rm -rf /var/lib/apt/lists/*
