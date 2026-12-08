# Supervisor 2026.04+ no longer passes BUILD_FROM, so it needs a default.
ARG BUILD_FROM=ghcr.io/home-assistant/base-python:3.14-alpine3.23-2026.11.1

# unframeo publishes no image, so it is built from a pinned commit. The Go
# stage runs on the build machine and cross-compiles for the target.
FROM --platform=$BUILDPLATFORM golang:1.26-alpine AS unframeo
ARG UNFRAMEO_REF=7f2a6007a523052630f75352ab913cad4fa21c21
ARG TARGETARCH
RUN apk add --no-cache git
WORKDIR /src
RUN git init -q . \
    && git remote add origin https://github.com/borje/unframeo \
    && git fetch -q --depth 1 origin "${UNFRAMEO_REF}" \
    && git checkout -q FETCH_HEAD \
    && CGO_ENABLED=0 GOOS=linux GOARCH="${TARGETARCH}" \
       go build -trimpath -ldflags=-s -o /out/unframeo ./cmd/unframeo

FROM ${BUILD_FROM}
ARG BUILD_VERSION=dev

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt

COPY --from=unframeo /out/unframeo /usr/local/bin/unframeo
COPY rootfs /
RUN chmod a+x /etc/s6-overlay/s6-rc.d/unframeo/run /etc/s6-overlay/s6-rc.d/unframeo/finish

ENV APP_VERSION=${BUILD_VERSION} \
    PYTHONPATH=/app

LABEL io.hass.type="addon" \
      io.hass.version="${BUILD_VERSION}" \
      org.opencontainers.image.source="https://github.com/carpet/ha-unframeo" \
      org.opencontainers.image.licenses="GPL-3.0-or-later"
