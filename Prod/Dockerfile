# Single-container image for the Python fleet API (Prod/). Live vendor
# cameras are still handed to the browser as direct vendor URLs - nothing
# real is relayed through here. The only media this image runs is the DEMO
# feeds (see demo.py): ffmpeg loops Prod/demo/1..4.mp4 into a localhost-only
# MediaMTX, and the API proxies their HLS at /api/demo/N/. If a clip or either
# binary is missing the demo just switches itself off.
#
# Build context = the repository root, to match prototype/Dockerfile's
# convention:
#
#   docker build -t bms-dev-py:latest -f Prod/Dockerfile .

FROM python:3.11-alpine

# MediaMTX: static binary from the upstream release (same version tested
# locally). TARGETARCH is set by BuildKit; defaults to amd64 for the cluster.
ARG MEDIAMTX_VERSION=v1.22.1
ARG TARGETARCH=amd64

# Numeric UID/GID (10001) so Kubernetes runAsNonRoot can verify the user is
# non-root — a named user (USER app) fails that check. Same UID as
# prototype's image so both can share the same securityContext block.
RUN apk add --no-cache ca-certificates wget ffmpeg \
    && case "$TARGETARCH" in arm64) MTX_ARCH=arm64 ;; *) MTX_ARCH=amd64 ;; esac \
    && wget -qO- "https://github.com/bluenviron/mediamtx/releases/download/${MEDIAMTX_VERSION}/mediamtx_${MEDIAMTX_VERSION}_linux_${MTX_ARCH}.tar.gz" \
       | tar -xz -C /usr/local/bin mediamtx \
    && addgroup -S -g 10001 app && adduser -S -u 10001 -G app app \
    && mkdir -p /config && chown 10001:10001 /config

WORKDIR /app
COPY Prod/*.py ./
COPY Prod/vendorclients/ ./vendorclients/
COPY Prod/vendors/ ./vendors/
COPY Prod/services/ ./services/
# mediamtx.yml + demo clips 1..4.mp4 (~22 MB together).
COPY Prod/demo/ ./demo/

USER 10001
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD wget -q -O- http://127.0.0.1:8080/health || exit 1
ENTRYPOINT ["python", "main.py"]
